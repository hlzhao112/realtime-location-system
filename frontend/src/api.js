const TOKEN_KEY = "trolley_token";

export function getToken() {
  return localStorage.getItem(TOKEN_KEY) || "";
}

export function setToken(t) {
  if (t) localStorage.setItem(TOKEN_KEY, t);
  else localStorage.removeItem(TOKEN_KEY);
}

async function request(path, opts = {}) {
  const { timeoutMs, ...fetchOpts } = opts;
  const headers = { ...(fetchOpts.headers || {}) };
  const token = getToken();
  if (token) headers.Authorization = `Bearer ${token}`;
  if (fetchOpts.body && !(fetchOpts.body instanceof FormData) && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }
  const ctrl = timeoutMs ? new AbortController() : null;
  const timer = ctrl ? setTimeout(() => ctrl.abort(), timeoutMs) : null;
  try {
    const res = await fetch(path, { ...fetchOpts, headers, signal: ctrl?.signal });
    if (res.status === 401) {
      setToken("");
      throw new Error("未登录或会话已过期");
    }
    const ct = res.headers.get("content-type") || "";
    if (ct.includes("application/json")) {
      const data = await res.json();
      if (!res.ok) {
        const msg = data.detail || data.message || res.statusText;
        throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
      }
      return data;
    }
    if (!res.ok) {
      if (res.status >= 500) throw new Error("推送服务超时或内部错误，请稍后重试");
      throw new Error((await res.text()) || res.statusText);
    }
    return res;
  } catch (e) {
    if (e?.name === "AbortError") throw new Error("客户接口超时，请检查推送 URL / 网络后重试");
    throw e;
  } finally {
    if (timer) clearTimeout(timer);
  }
}

function pushQuery(q, merge, extra = {}) {
  const p = new URLSearchParams();
  p.set("q", q || "");
  p.set("merge", merge ? "true" : "false");
  if (extra.page) p.set("page", String(extra.page));
  if (extra.pageSize) p.set("pageSize", String(extra.pageSize));
  if (extra.startTime) p.set("startTime", extra.startTime);
  if (extra.endTime) p.set("endTime", extra.endTime);
  if (extra.tz) p.set("tz", extra.tz);
  if (extra.line) p.set("line", extra.line);
  if (extra.area) p.set("area", extra.area);
  if (extra.pc) p.set("pc", extra.pc);
  return p.toString();
}

export const api = {
  login: (username, password) =>
    request("/api/v1/auth/login", { method: "POST", body: JSON.stringify({ username, password }) }),
  me: () => request("/api/v1/auth/me"),
  password: (old_password, new_password) =>
    request("/api/v1/auth/password", { method: "POST", body: JSON.stringify({ old_password, new_password }) }),
  projects: () => request("/api/v1/projects"),
  project: (pid) => request(`/api/v1/projects/${pid}`),
  createProject: (body) => request("/api/v1/projects", { method: "POST", body: JSON.stringify(body) }),
  updateProject: (pid, body) => request(`/api/v1/projects/${pid}`, { method: "PUT", body: JSON.stringify(body) }),
  copyProject: (pid, body) => request(`/api/v1/projects/${pid}/copy`, { method: "POST", body: JSON.stringify(body) }),
  deleteProject: (pid) => request(`/api/v1/projects/${pid}`, { method: "DELETE" }),
  patchCfg: (pid, group, values) =>
    request(`/api/v1/projects/${pid}/cfg`, { method: "PATCH", body: JSON.stringify({ group, values }) }),
  patchTpl: (pid, body) => request(`/api/v1/projects/${pid}/template`, { method: "PATCH", body: JSON.stringify(body) }),
  patchLine: (pid, code, body) =>
    request(`/api/v1/projects/${pid}/lines/${encodeURIComponent(code)}`, { method: "PATCH", body: JSON.stringify(body) }),
  patchProc: (pid, line, code, body) =>
    request(`/api/v1/projects/${pid}/lines/${encodeURIComponent(line)}/procedures/${encodeURIComponent(code)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  orderProcs: (pid, line, codes) =>
    request(`/api/v1/projects/${pid}/lines/${encodeURIComponent(line)}/procedures/order`, {
      method: "PUT",
      body: JSON.stringify({ codes }),
    }),
  patchArea: (pid, line, proc, area, body) =>
    request(
      `/api/v1/projects/${pid}/areas/${encodeURIComponent(line)}/${encodeURIComponent(proc)}/${encodeURIComponent(area)}`,
      { method: "PATCH", body: JSON.stringify(body) }
    ),
  patchTrolley: (pid, tz, body) =>
    request(`/api/v1/projects/${pid}/trolleys/${encodeURIComponent(tz)}`, { method: "PATCH", body: JSON.stringify(body) }),
  testApi: (pid) => request(`/api/v1/projects/${pid}/test-api`, { method: "POST" }),
  resetToken: (pid) => request(`/api/v1/projects/${pid}/token/reset`, { method: "POST" }),
  previewTagsDraft: async (posFile, noFile) => {
    const fd = new FormData();
    fd.append("pos", posFile);
    fd.append("no", noFile);
    return request("/api/v1/imports/tags/preview", { method: "POST", body: fd });
  },
  previewTags: async (pid, posFile, noFile) => {
    const fd = new FormData();
    fd.append("pos", posFile);
    fd.append("no", noFile);
    return request(`/api/v1/projects/${pid}/imports/tags/preview`, { method: "POST", body: fd });
  },
  commitTags: (pid, payload) =>
    request(`/api/v1/projects/${pid}/imports/tags/commit`, { method: "POST", body: JSON.stringify(payload) }),
  previewTzDraft: async (file) => {
    const fd = new FormData();
    fd.append("file", file);
    return request("/api/v1/imports/trolleys/preview", { method: "POST", body: fd });
  },
  previewTz: async (pid, file) => {
    const fd = new FormData();
    fd.append("file", file);
    return request(`/api/v1/projects/${pid}/imports/trolleys/preview`, { method: "POST", body: fd });
  },
  commitTz: (pid, trolleys) =>
    request(`/api/v1/projects/${pid}/imports/trolleys/commit`, { method: "POST", body: JSON.stringify({ trolleys }) }),
  templateUrl: (kind) => `/api/v1/templates/${kind}`,
  exportUrl: (pid, kind) => `/api/v1/projects/${pid}/exports/${kind}`,
  board: (pid) => request(`/api/v1/projects/${pid}/board`),
  runtime: (pid, body) => request(`/api/v1/projects/${pid}/runtime`, { method: "PATCH", body: JSON.stringify(body) }),
  placeTrolley: (pid, tz, body) =>
    request(`/api/v1/projects/${pid}/trolleys/${encodeURIComponent(tz)}/place`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  pushes: (pid, q = "", merge = false, extra = {}) =>
    request(`/api/v1/projects/${pid}/pushes?${pushQuery(q, merge, extra)}`),
  pushPayload: (pid, id) => request(`/api/v1/projects/${pid}/pushes/${id}/payload`),
  pushOne: (pid, id) => {
    // #region agent log
    fetch("http://127.0.0.1:7277/ingest/5e8a966a-6491-48f9-aacb-578ada25c074", { method: "POST", headers: { "Content-Type": "application/json", "X-Debug-Session-Id": "7c60c2" }, body: JSON.stringify({ sessionId: "7c60c2", runId: "post-fix", hypothesisId: "E", location: "api.js:pushOne", message: "api-push-start", data: { pid, id }, timestamp: Date.now() }) }).catch(() => {});
    // #endregion
    return request(`/api/v1/projects/${pid}/pushes/${id}/push`, { method: "POST", timeoutMs: 25000 });
  },
  editPush: (pid, id, body) =>
    request(`/api/v1/projects/${pid}/pushes/${id}/edit`, { method: "POST", body: JSON.stringify(body) }),
  batchPush: (pid, body = {}) =>
    request(`/api/v1/projects/${pid}/pushes/batch`, { method: "POST", body: JSON.stringify(body), timeoutMs: 120000 }),
  assets: (pid) => request(`/api/v1/projects/${pid}/assets`),
  exportAssetTrolleysUrl: (pid) => `/api/v1/projects/${pid}/assets/trolleys.xlsx`,
  exportAssetTagsUrl: (pid) => `/api/v1/projects/${pid}/assets/tags.xlsx`,
  testStart: (pid) => request(`/api/v1/projects/${pid}/test/start`, { method: "POST" }),
  testStop: (pid) => request(`/api/v1/projects/${pid}/test/stop`, { method: "POST" }),
  testClear: (pid) => request(`/api/v1/projects/${pid}/test/clear`, { method: "POST" }),
  testSpeed: (pid, mode) =>
    request(`/api/v1/projects/${pid}/test/speed`, { method: "POST", body: JSON.stringify({ mode }) }),
  mqttStatus: () => request("/api/v1/mqtt/status"),
  mqttRaw: (pid = "", limit = 1000) =>
    request(`/api/v1/mqtt/raw?pid=${encodeURIComponent(pid)}&limit=${encodeURIComponent(limit)}`),
  mqttRawRefresh: () => request("/api/v1/mqtt/raw/refresh", { method: "POST", timeoutMs: 30000 }),
  rawRefetch: (pid) =>
    request(`/api/v1/projects/${pid}/raw/refetch`, { method: "POST", timeoutMs: 30000 }),
  raw: (pid, day = "", q = "", extra = {}) => {
    const params = new URLSearchParams({ day, q });
    if (extra.recordFrom) params.set("recordFrom", extra.recordFrom);
    if (extra.recordTo) params.set("recordTo", extra.recordTo);
    return request(`/api/v1/projects/${pid}/raw?${params}`);
  },
  rawDevice: (pid, id, day = "") =>
    request(`/api/v1/projects/${pid}/raw/devices/${encodeURIComponent(id)}?day=${encodeURIComponent(day)}`),
  logs: (pid, q = "") => request(`/api/v1/projects/${pid}/logs?q=${encodeURIComponent(q)}`),
  clearLogs: (pid) => request(`/api/v1/projects/${pid}/logs`, { method: "DELETE" }),
  exportPushesUrl: (pid, q, merge, extra = {}) =>
    `/api/v1/projects/${pid}/pushes/export?${pushQuery(q, merge, extra)}`,
  exportRawUrl: (pid, extra = {}) => {
    const params = new URLSearchParams();
    if (extra.q) params.set("q", extra.q);
    if (extra.recordFrom) params.set("recordFrom", extra.recordFrom);
    if (extra.recordTo) params.set("recordTo", extra.recordTo);
    if (extra.day) params.set("day", extra.day);
    if (extra.tz) params.set("tz", extra.tz);
    if (extra.line) params.set("line", extra.line);
    if (extra.area) params.set("area", extra.area);
    if (extra.pc) params.set("pc", extra.pc);
    if (extra.merge) params.set("merge", "true");
    if (extra.hideUnmatched) params.set("hideUnmatched", "true");
    return `/api/v1/projects/${pid}/raw/export?${params}`;
  },
  exportLogsUrl: (pid, q) => `/api/v1/projects/${pid}/logs/export?q=${encodeURIComponent(q || "")}`,
  acceptance: (pid) => request(`/api/v1/projects/${pid}/acceptance`),
  acceptanceDays: (pid, days) =>
    request(`/api/v1/projects/${pid}/acceptance/valid-days`, { method: "PUT", body: JSON.stringify({ days }) }),
  acceptanceEnable: (pid) => request(`/api/v1/projects/${pid}/acceptance/enable`, { method: "POST" }),
  acceptanceDisable: (pid) => request(`/api/v1/projects/${pid}/acceptance/disable`, { method: "POST" }),
  acceptanceSeat: (pid, seatId) =>
    request(`/api/v1/projects/${pid}/acceptance/seat`, { method: "POST", body: JSON.stringify({ seatId }) }),
  acceptanceStart: (pid) => request(`/api/v1/projects/${pid}/acceptance/start`, { method: "POST" }),
  acceptanceClear: (pid) => request(`/api/v1/projects/${pid}/acceptance/clear`, { method: "POST" }),
  exportAcceptanceUrl: (pid, q = "") =>
    `/api/v1/projects/${pid}/acceptance/export?q=${encodeURIComponent(q || "")}`,
};

export async function downloadAuth(url, filename) {
  const res = await fetch(url, { headers: { Authorization: `Bearer ${getToken()}` } });
  if (!res.ok) throw new Error("下载失败");
  const blob = await res.blob();
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  a.click();
  URL.revokeObjectURL(a.href);
}
