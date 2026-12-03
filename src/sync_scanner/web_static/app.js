"use strict";
const $ = (id) => document.getElementById(id);
const state = {snapshot: null, config: null, tab: "overview", timer: null, fetching: false, dirty: false, authenticated: false, saveError: "", busy: false, saving: false, refreshSeconds: 15, dialogReturnFocus: null};
const count = (value) => value == null ? "—" : Number(value).toLocaleString("zh-CN");
const date = (value) => value ? new Date(typeof value === "number" ? value * 1000 : value).toLocaleString("zh-CN", {hour12: false}) : "—";
const bytes = (value) => {if (value == null) return "—"; let n = Number(value), i = 0; const units = ["B", "KiB", "MiB", "GiB", "TiB"]; while (n >= 1024 && i < 4) {n /= 1024; i++;} return `${n.toFixed(i ? 1 : 0)} ${units[i]}`;};
const node = (tag, text, cls) => {const el = document.createElement(tag); if (text != null) el.textContent = String(text); if (cls) el.className = cls; return el;};
const tag = (text, cls = "") => node("span", text, `tag ${cls}`);
const commandNames = {run: "备份任务", scan: "本地扫描", adopt: "接管已有备份", init: "初始化", verify: "备份校验", parity: "映射校验", "retry-reset": "重置重试", "approve-changes": "批准变更"};
const resultNames = {ok: "已完成", failed: "有未完成项", paused: "异常暂停", budget_exhausted: "预算已用尽", interrupted: "运行中断", running: "正在运行"};
const reasonText = value => {const reasons = {"HTTP 401": "认证失败", "HTTP 403": "访问被拒绝", "HTTP 413": "文件超过服务限制", "HTTP 429": "网盘限制请求频率", "HTTP 507": "网盘存储空间不足", "HTTP 503": "服务暂时不可用", "HTTP 504": "网关超时"}; return reasons[value] ? `${reasons[value]}（${value}）` : value;};
function notice(text) {$('message').hidden = !text; $('message').textContent = text || ""; $('message').setAttribute("aria-live", text ? "polite" : "off");}
function focusLogin() {window.setTimeout(() => $('token')?.focus({preventScroll: true}), 0);}
function signedOut() {state.authenticated = false; state.config = null; state.snapshot = null; state.dirty = false; clearTimeout(state.timer); if ($('run-dialog').open) $('run-dialog').close(); $('app').hidden = true; $('login').hidden = false; $('token').setAttribute("aria-invalid", "false"); focusLogin();}
async function api(path, data) {
  const options = {credentials: "same-origin", cache: "no-store"};
  if (data !== undefined) Object.assign(options, {method: "POST", headers: {"Content-Type": "application/json", "X-Scanner-Request": "1"}, body: JSON.stringify(data)});
  const response = await fetch(path, options);
  const value = await response.json();
  if (!response.ok) {if (response.status === 401 && path !== "/api/login") signedOut(); throw new Error(value.error || "请求失败");}
  return value;
}
function runStatus(run) {
  if (!run.complete) return state.snapshot?.busy && state.snapshot?.history[0]?.id === run.id ? ["正在运行", "blue"] : ["未正常结束", "bad"];
  return [resultNames[run.status] || run.status || "未知", run.status === "ok" ? "ok" : run.status === "budget_exhausted" ? "wait" : "bad"];
}
function renderRotation(data) {
  const rotation = data.rotation, dests = data.destinations;
  const order = rotation.order || dests.map(d => d.name);
  const scheduled = rotation.scheduled_destination;
  const index = order.indexOf(scheduled);
  const sequence = index < 0 ? order : [...order.slice(index), ...order.slice(0, index)];
  $('rotation-note').textContent = rotation.enabled ? `按天循环 · UTC${rotation.utc_offset}` : "未启用轮换，每次处理全部目的地";
  $('rotation').replaceChildren(...sequence.map((name, i) => {
    const dest = dests.find(d => d.name === name);
    const step = node("div", null, `rotation-step ${i === 0 && scheduled ? "active" : ""}`);
    const day = node("div", rotation.enabled && scheduled ? ["今天", "明天", "后天"][i] || `${i} 天后` : "备份目的地", "day");
    if (i === 0 && scheduled) day.append(tag("本日目标", "blue"));
    step.append(day, node("strong", name), node("div", dest?.remote || "", "remote")); return step;
  }));
}
function renderMetrics(data) {
  const destinations = data.destinations || [];
  const reports = data.ledger?.destinations || {};
  const reportValues = destinations.map(dest => reports[dest.name]).filter(Boolean);
  const pending = reportValues.reduce((total, report) => total + Number(report.pending || 0), 0);
  const deletable = reportValues.reduce((total, report) => total + Number(report.deletable || 0), 0);
  const waiting = reportValues.reduce((total, report) => total + Number(report.retry_waiting || 0), 0);
  const stopped = reportValues.reduce((total, report) => total + Number(report.retry_stopped || 0), 0);
  const guardLatched = !!data.ledger?.change_guard?.latched;
  const ready = reportValues.filter(report => !report.blocked && !report.retry_stopped && !guardLatched).length;
  const last = data.history?.[0];
  $('metric-destinations').textContent = `${destinations.length} 个`;
  $('metric-destinations-note').textContent = data.ledger ? `${ready} 个已就绪` : "等待首次账本统计";
  $('metric-pending').textContent = data.ledger ? count(pending) : "—";
  $('metric-pending-note').textContent = data.ledger ? `已备份 ${count(reportValues.reduce((total, report) => total + Number(report.ok || 0), 0))} 个${deletable ? ` · 待删远端 ${count(deletable)} 个` : ""}` : "包含等待重试";
  $('metric-retry').textContent = data.ledger ? count(waiting + stopped) : "—";
  $('metric-retry-note').textContent = data.ledger ? `等待 ${count(waiting)} · 停止 ${count(stopped)}` : "等待或停止重试";
  $('metric-last-run').textContent = last ? runStatus(last)[0] : "—";
  $('metric-last-run-note').textContent = last ? (last.finished_at ? date(last.finished_at) : `开始于 ${date(last.started_at)}`) : "还没有运行摘要";
}
function renderActivity(data) {
  const panel = $('activity'); panel.className = "activity"; panel.replaceChildren();
  const active = data.current, guard = data.ledger?.change_guard;
  if (data.busy) {
    const a = active?.activity || {};
    const names = {starting: "任务正在启动", scanning: "正在扫描本地文件", adopting: "正在接管已有备份", checking: "正在校验路径映射", verifying: "正在校验备份", approving: "正在核对变更", resetting: "正在重置重试", uploading: "正在上传", deleting: "正在删除远端副本", waiting: "等待下次重试", finished: "正在完成任务"};
    panel.append(node("h2", `${names[a.phase] || "备份或维护任务正在运行"}${a.destination ? " · " + a.destination : ""}`));
    panel.append(node("p", a.phase === "waiting" ? `下次允许重试：${date(a.next_retry_at)}` : a.phase === "uploading" ? `源目录：${a.source || "—"}，第 ${a.batch || "—"} 批` : a.phase === "deleting" ? `已删除 ${count(a.deleted || 0)} 个远端副本，待处理 ${count(a.delete_deferred || 0)} 个` : "任务运行期间仍可查看页面，配置保存暂时停用。"));
    const stats = active?.stats;
    if (stats && a.phase === "uploading") {
      const metrics = node("div", null, "activity-metrics");
      for (const [label, value] of [["当前批次传输计数", bytes(stats.bytes)], ["当前速率", `${bytes(stats.speed)}/s`], ["本批完成文件", count(stats.transfers)]]) {
        const item = node("div", label); item.append(node("strong", value)); metrics.append(item);
      }
      panel.append(metrics);
      if (stats.files?.[0]?.name) panel.append(node("p", `当前文件：${stats.files[0].name}`));
      panel.append(node("p", `日志更新时间：${date(stats.time)}`, "small"));
    }
  } else if (guard?.latched) {
    panel.classList.add("bad"); panel.append(node("h2", "异常变更保护已暂停上传"), node("p", "请先核对本地文件和变更报告，再通过命令行显式批准；修改阈值不会解除已有暂停。"));
  } else {
    const stopped = Object.values(data.ledger?.destinations || {}).reduce((n, d) => n + d.retry_stopped, 0);
    const last = data.history[0];
    if (stopped) {panel.classList.add("wait"); panel.append(node("h2", `${count(stopped)} 个文件已停止自动重试`), node("p", "查看目的地状态与运行记录。排除故障后，使用 retry-reset --dest 名称 恢复。"));}
    else if (last && (!last.complete || last.status !== "ok")) {panel.classList.add("wait"); panel.append(node("h2", `最近任务：${runStatus(last)[0]}`), node("p", "当前没有任务运行。请查看运行详情中的结果和提示。"));}
    else panel.append(node("h2", "当前空闲，等待计划任务"), node("p", last ? `最近任务结束于 ${date(last.finished_at)}。页面不会自行发起备份。` : "尚无运行记录。完成初始化和接管后，计划任务的结果将出现在这里。"));
  }
}
function renderDestinations(data) {
  $('ledger-time').textContent = data.ledger_at ? `${data.stale ? "上次统计" : "统计更新"}：${date(data.ledger_at)}` : "等待首次账本统计";
  $('destinations').replaceChildren(...data.destinations.map(dest => {
    const report = data.ledger?.destinations[dest.name];
    const row = node("tr"); const identity = node("td"); identity.append(node("strong", dest.name));
    for (const mapping of dest.maps) identity.append(node("div", `${dest.remote}:${mapping.remote_base}`, "path"));
    let text = "尚无统计", cls = "";
    if (report) {
      if (report.blocked) {text = "待验证 / 接管"; cls = "wait";}
      else if (data.ledger.change_guard.latched) {text = "异常暂停"; cls = "bad";}
      else if (report.retry_stopped) {text = "重试已停止"; cls = "bad";}
      else if (report.retry_waiting) {text = "等待重试"; cls = "wait";}
      else if (report.pending) {text = "有待传文件"; cls = "blue";}
      else {text = "已备份"; cls = "ok";}
    }
    const status = node("td"); status.append(tag(text, cls));
    if (report?.retry_destination?.reason) status.append(node("div", reasonText(report.retry_destination.reason), "path"));
    if (report?.next_retry_at) status.append(node("div", `可重试于 ${date(report.next_retry_at)}`, "path"));
    const values = [["已备份", "ok"], ["待传", "pending"], ["待删远端", "deletable"], ["已删除", "deleted"], ["等待重试", "retry_waiting"], ["停止重试", "retry_stopped"]].map(([label, key]) => {
      const cell = node("td", count(report?.[key])); cell.dataset.label = label; return cell;
    });
    row.append(identity, status, ...values);
    return row;
  }));
}
function renderRuns(target, runs) {
  if (!runs.length) {target.replaceChildren(node("div", "暂无符合条件的运行记录", "empty")); return;}
  target.replaceChildren(...runs.map(run => {
    const [label, cls] = runStatus(run); const row = node("div", null, "run-row"); row.tabIndex = 0; row.setAttribute("role", "button");
    const info = node("div", commandNames[run.command] || run.command || "任务"); info.append(node("small", date(run.started_at)));
    const dests = Object.entries(run.destinations || {}); const names = dests.map(([name]) => name).join("、") || (run.activity?.destinations || []).join("、") || "—";
    const uploaded = dests.reduce((n, [, d]) => n + (d.uploaded || 0), 0);
    const failed = dests.reduce((n, [, d]) => n + (d.failed || 0), 0);
    const deleted = dests.reduce((n, [, d]) => n + (d.deleted || 0), 0);
    const detail = node("div", names, "run-count value");
    detail.append(node("small", `上传 ${count(uploaded)} 个文件${failed ? ` · 失败 ${count(failed)}` : ""}${deleted ? ` · 删除 ${count(deleted)}` : ""}`));
    const transfer = node("div", bytes(dests.reduce((n, [, d]) => n + (d.bytes || 0), 0)), "run-transfer value"); transfer.append(node("small", run.elapsed != null ? `${Math.round(run.elapsed)} 秒` : "尚无结束摘要"));
    row.setAttribute("aria-label", `${commandNames[run.command] || run.command || "任务"}，${label}，开始于 ${date(run.started_at)}。打开运行详情`);
    row.setAttribute("aria-haspopup", "dialog");
    row.append(node("span", cls === "ok" ? "✓" : cls === "blue" ? "…" : "!", `run-icon ${cls}`), info, detail, transfer, tag(label, cls));
    row.addEventListener("click", () => openRun(run.id)); row.addEventListener("keydown", e => {if (e.key === "Enter" || e.key === " ") {e.preventDefault(); openRun(run.id);}});
    return row;
  }));
}
function renderHistory() {
  const runs = state.snapshot?.history || [], filter = $('history-filter').value;
  renderRuns($('all-runs'), runs.filter(r => filter === "all" || (filter === "ok" ? r.status === "ok" : r.status !== "ok")));
  renderRuns($('recent-runs'), runs.slice(0, 4));
}
const runMetricLabels = {
  planned: "计划", planned_bytes: "计划字节", uploaded: "已上传", bytes: "传输计数", deletable: "计划删除",
  failed: "失败", deferred: "延后", remaining: "剩余", pending: "待传", missing: "本地缺失",
  deleted: "已删除", delete_failed: "删除失败", delete_deferred: "删除延后", delete_skipped: "删除跳过",
  retries: "重试文件", retry_batches: "重试批次", retry_waiting: "等待重试", retry_stopped: "停止重试",
  ready: "可重试", oversized: "超限文件", large_files: "大文件", checked: "已校验", passed: "通过",
  downloaded: "下载校验", remote_only: "远端独有", matched: "匹配", local_only: "本地独有",
  size_mismatch: "尺寸不符", files: "文件", skipped: "跳过", directories: "目录", errors_count: "错误",
  elapsed: "耗时", unreadable: "不可读", baseline_files: "基准文件", current_files: "当前文件",
  changed: "变化", new: "新增", affected: "受影响", ratio: "比例", scanned: "扫描文件",
  new_count: "新增", changed_count: "变化", missing_count: "本地缺失", recovered: "恢复",
  uploaded_count: "总上传", uploaded_bytes: "上传字节", error_count: "错误数", total: "总计"
};
const runMetricOrder = ["planned", "planned_bytes", "uploaded", "bytes", "deletable", "failed", "deferred", "remaining",
  "pending", "missing", "deleted", "delete_failed", "delete_deferred", "delete_skipped", "retries",
  "retry_batches", "retry_waiting", "retry_stopped", "ready", "oversized", "large_files", "checked",
  "passed", "downloaded", "remote_only"];
function formatRunMetric(key, value) {
  if (value == null) return "—";
  if (["bytes", "planned_bytes", "uploaded_bytes"].includes(key)) return bytes(value);
  if (key === "elapsed") return `${Math.round(Number(value))} 秒`;
  if (key === "ratio") return `${(Number(value) * 100).toFixed(2)}%`;
  if (["next_retry_at", "started_at", "finished_at"].includes(key) && typeof value === "number") return date(value);
  if (typeof value === "number") return count(value);
  if (typeof value === "boolean") return value ? "是" : "否";
  return String(value);
}
function runMetricGrid(values) {
  const grid = node("div", null, "run-metrics");
  for (const [key, label] of Object.entries(runMetricLabels)) {
    if (!(key in values) || values[key] == null || values[key] === "") continue;
    if (!(key === "total" || runMetricOrder.includes(key) || ["scanned", "new_count", "changed_count", "missing_count", "recovered", "uploaded_count", "uploaded_bytes", "error_count"].includes(key))) continue;
    const item = node("div", null, "run-metric");
    item.append(node("span", label), node("strong", formatRunMetric(key, values[key])));
    grid.append(item);
  }
  return grid;
}
function appendSourceSummary(container, sources) {
  const list = node("div", null, "run-sources");
  for (const [name, data] of Object.entries(sources || {})) {
    const row = node("div", null, "run-source");
    row.append(node("strong", name));
    const bits = [];
    for (const key of ["files", "skipped", "directories", "errors_count", "elapsed", "planned", "bytes",
                       "retries", "ready", "missing", "matched", "local_only", "remote_only", "size_mismatch",
                       "checked", "passed", "failed", "downloaded", "baseline_files", "current_files", "changed",
                       "new", "affected", "ratio", "unreadable"]) {
      if (data[key] !== undefined && data[key] !== null && data[key] !== "") {
        bits.push(`${runMetricLabels[key] || key} ${formatRunMetric(key, data[key])}`);
      }
    }
    if (Array.isArray(data.errors) && data.errors.length) bits.push(`错误 ${data.errors.length}`);
    row.append(node("span", bits.join(" · ") || "—"));
    list.append(row);
  }
  container.append(list);
}
async function openRun(id, eventPage = 1) {
  state.dialogReturnFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  $('run-dialog').setAttribute("aria-busy", "true");
  $('run-dialog').showModal(); $('run-detail').replaceChildren(node("p", "正在读取…", "muted"));
  try {
    const detail = await api(`/api/runs/${encodeURIComponent(id)}?event_page=${encodeURIComponent(eventPage)}`), s = detail.summary;
    $('detail-title').textContent = `${commandNames[s.command] || detail.activity.command || "任务"} · ${date(s.started_at || detail.activity.started_at)}`;
    const body = $('run-detail'); body.replaceChildren();
    const results = node("div", null, "detail-grid");
    for (const [label, value] of [["结果", resultNames[s.status] || "尚未结束"], ["退出码", s.exit_code ?? "—"], ["运行时长", s.elapsed == null ? "—" : `${Math.round(s.elapsed)} 秒`], ["Run ID", s.run_id ?? "—"]]) {
      const item = node("div"); item.append(node("span", label), node("strong", value)); results.append(item);
    }
    body.append(results);

    const overview = node("section", null, "run-section");
    overview.append(node("h3", "运行摘要"), runMetricGrid(s));
    if (s.rotation?.selected_destinations?.length) overview.append(node("p", `本次目的地：${s.rotation.selected_destinations.join("、")}`, "small muted"));
    body.append(overview);

    if (Object.keys(s.sources || {}).length) {
      const scan = node("section", null, "run-section");
      scan.append(node("h3", "扫描明细"));
      appendSourceSummary(scan, s.sources);
      body.append(scan);
    }

    for (const [name, dest] of Object.entries(s.destinations || {})) {
      const card = node("section", null, "run-dest");
      const head = node("div", null, "run-dest-head");
      head.append(node("h3", name));
      if (dest.blocked) head.append(tag("已阻止", "bad"));
      if (dest.paused) head.append(tag("异常暂停", "bad"));
      if (dest.budget_exhausted) head.append(tag("预算耗尽", "wait"));
      if (dest.retry_destination?.state && dest.retry_destination.state !== "ready") head.append(tag(`重试 ${dest.retry_destination.state}`, "wait"));
      card.append(head, runMetricGrid(dest));
      if (dest.next_retry_at) card.append(node("p", `下次重试：${date(dest.next_retry_at)}`, "small muted"));
      if (Object.keys(dest.sources || {}).length) {
        card.append(node("h4", "按源明细"));
        appendSourceSummary(card, dest.sources);
      }
      if (Array.isArray(dest.errors) && dest.errors.length) {
        const details = node("details", null, "run-errors");
        details.append(node("summary", `错误明细（${dest.errors.length}）`));
        const list = node("ul");
        for (const message of dest.errors) list.append(node("li", String(message)));
        details.append(list); card.append(details);
      }
      if (Array.isArray(dest.retry_files) && dest.retry_files.length) {
        const details = node("details", null, "run-details");
        details.append(node("summary", `重试明细（${dest.retry_files.length}）`));
        const list = node("ul");
        for (const row of dest.retry_files) list.append(node("li", `${row.path || "—"} · ${row.state || "—"} · 尝试 ${row.attempts ?? "—"} · ${row.reason || "—"}`));
        details.append(list); card.append(details);
      }
      body.append(card);
    }

    if (Object.keys(s.change_guard?.sources || {}).length) {
      const guard = node("section", null, "run-section");
      guard.append(node("h3", "异常变更保护"));
      appendSourceSummary(guard, s.change_guard.sources);
      body.append(guard);
    }
    for (const message of [s.error, ...(s.warnings || []), ...(s.change_guard?.reasons || [])].filter(Boolean)) body.append(node("p", message, "notice"));
    const eventsSection = node("section", null, "run-section run-events");
    eventsSection.append(node("h3", "文件事件"));
    const eventTotal = Number(detail.event_total || 0), eventPageNumber = Number(detail.event_page || 1), eventPages = Number(detail.event_pages || 1);
    const eventNote = `共 ${count(eventTotal)} 条 · 第 ${eventPageNumber} / ${eventPages} 页（最新在前）${detail.event_truncated ? " · 早期事件已截断" : ""}`;
    eventsSection.append(node("p", eventNote, "small muted"));
    if (eventPages > 1) {
      const pager = node("div", null, "event-pager");
      const newer = node("button", "较新");
      newer.type = "button"; newer.disabled = !detail.event_has_newer;
      newer.addEventListener("click", () => openRun(id, eventPageNumber - 1));
      const older = node("button", "更早");
      older.type = "button"; older.disabled = !detail.event_has_older;
      older.addEventListener("click", () => openRun(id, eventPageNumber + 1));
      pager.append(newer, older); eventsSection.append(pager);
    }
    if (!detail.events.length) eventsSection.append(node("p", "没有可显示的文件事件。任务可能没有待传文件，或尚未进入上传阶段。", "empty"));
    for (const event of detail.events) {
      const item = node("div", null, "event");
      item.append(tag(reasonText(event.message), event.kind === "error" ? "bad" : "ok"), node("span", ` ${event.path}`), node("small", date(event.time)));
      eventsSection.append(item);
    }
    eventsSection.append(node("p", detail.note, "small muted"));
    body.append(eventsSection);
    if (eventPage > 1) requestAnimationFrame(() => eventsSection.scrollIntoView({block: "start"}));
  } catch (error) {$('run-detail').replaceChildren(node("p", error.message, "error"));}
  finally {$('run-dialog').setAttribute("aria-busy", "false"); if ($('run-dialog').open) $('close-dialog').focus({preventScroll: true});}
}

function schedule() {clearTimeout(state.timer); if (state.authenticated && $('auto-refresh').checked && !document.hidden) state.timer = setTimeout(refresh, state.refreshSeconds * 1000);}
async function refresh() {
  if (state.fetching || !state.authenticated || document.hidden) {schedule(); return;}
  state.fetching = true; $('refresh').disabled = true; $('refresh').setAttribute("aria-busy", "true");
  try {
    const data = await api('/api/status'); state.snapshot = data; state.busy = data.busy; state.refreshSeconds = Number(data.refresh_seconds) || 15;
    $('today').textContent = `${data.rotation.date || new Date().toLocaleDateString("sv-SE")} · NAS 备份`;
    renderMetrics(data); renderRotation(data); renderActivity(data); renderDestinations(data); renderHistory();
    if (data.note) notice(data.note);
    else if (data.stale && data.busy) notice("任务正在运行，账本统计保留上次结果；当前阶段和传输信息继续更新。");
    else notice("");
    $('updated').textContent = `页面更新于 ${date(data.now)}`;
    if (state.config) updateSaveState();
  } catch (error) {notice(`${error.message}。页面保留上次结果，请稍后刷新。`);}
  finally {state.fetching = false; $('refresh').disabled = false; $('refresh').setAttribute("aria-busy", "false"); schedule();}
}
const fields = {
  general: {title: "限速与单次预算", fields: [["bwlimit", "上传限速（全局默认）", "text", "例如 20M；目的地有独立限速时以目的地为准"], ["max_transfer", "传输预算（全局默认）", "text", "例如 2G；包含失败重传计数"], ["max_duration", "运行时长（全局默认）", "text", "例如 4h；包含重试等待"], ["timeout", "HTTP 超时（全局默认）", "text", "例如 30m；目的地有独立超时时以目的地为准"], ["tpslimit", "每秒请求数", "number"], ["batch_size", "每批文件数", "integer"], ["max_file_size", "单文件上限", "optional", "留空表示不限制"], ["low_level_retries", "rclone 低层重试", "integer", "启用递增重试时建议设为 1"]]},
  retry: {title: "失败重试", fields: [["enabled", "启用递增重试", "boolean"], ["max_attempts", "最多尝试次数", "integer", "包含首次尝试"], ["initial_delay", "首次等待", "text"], ["max_delay", "最长基础等待", "text"], ["multiplier", "等待增长倍数", "number"], ["jitter", "随机延时比例", "number", "0.2 表示额外增加最多 20%"], ["wait_in_run", "本次任务内等待", "boolean"]]},
  rotation: {title: "每日轮换", fields: [["enabled", "启用轮换", "boolean"], ["start_date", "首个目的地起始日", "date"], ["utc_offset", "固定 UTC 时差", "text"], ["destinations", "轮换顺序", "order", "上下调整顺序，保存后按起始日期重新计算"]]},
  change_guard: {title: "异常变更保护", fields: [["enabled", "启用异常检查", "boolean"], ["max_affected_files", "修改或消失数上限", "integer"], ["max_affected_ratio", "受影响比例上限", "number", "0.1 表示 10%"], ["min_affected_files", "比例检查最小文件数", "integer"]]}
};
function updateSaveState() {
  const busy = state.busy, readonly = state.config?.readonly;
  $('settings-form').setAttribute("aria-busy", state.saving ? "true" : "false");
  $('settings-fields').querySelectorAll('fieldset').forEach(group => {group.disabled = state.saving;});
  $('reload-config').disabled = state.saving;
  $('save-config').disabled = state.saving || !!busy || !!readonly || !state.dirty;
  $('settings-state').textContent = state.saving ? "正在保存配置…" : readonly ? "当前服务为只读模式" : busy ? "任务正在运行，结束后可以保存" : state.saveError || (state.dirty ? "有未保存的修改" : "配置已载入");
  $('settings-state').classList.toggle('error', !!state.saveError && !readonly && !busy);
}
async function loadConfig() {
  if (state.saving) return;
  if (state.dirty && !confirm("重新载入将丢弃当前未保存的修改，继续吗？")) return;
  try {
    const config = await api('/api/config'); state.config = config; state.busy = config.busy; state.dirty = false; state.saveError = '';
    $('settings-loading').hidden = true; $('settings-form').hidden = false;
    $('settings-fields').replaceChildren();
    for (const [section, spec] of Object.entries(fields)) {
      const group = node("fieldset"); group.append(node("legend", spec.title));
      for (const [key, label, type, hint] of spec.fields) {
        const field = node("div", null, "field"), id = `${section}-${key}`, title = node(type === "order" ? "span" : "label", label);
        if (type === "order") title.id = `${id}-label`; else title.htmlFor = id;
        let input;
        if (type === "order") {
          input = node("div"); input.id = id; input.setAttribute("role", "group"); input.setAttribute("aria-labelledby", title.id);
          const draw = () => {
            const order = state.config.settings.rotation.destinations;
            input.replaceChildren(...order.map((name, i) => {
              const line = node("div", null, "order-item"); line.append(node("span", name));
              for (const [text, delta] of [["↑", -1], ["↓", 1]]) {
                const b = node("button", text); b.type = "button";
                b.setAttribute("aria-label", `${name}${delta < 0 ? "上移" : "下移"}`);
                b.disabled = config.readonly || i + delta < 0 || i + delta >= order.length;
                b.onclick = () => {
                  // Each save replaces config with the response. Reorder the
                  // current array so a second edit is included in the next save.
                  const current = state.config.settings.rotation.destinations;
                  [current[i], current[i + delta]] = [current[i + delta], current[i]];
                  state.dirty = true; draw(); updateSaveState();
                };
                line.append(b);
              }
              return line;
            }));
          };
          draw();
        } else {
          input = node("input"); input.id = id; input.dataset.section = section; input.dataset.key = key; input.dataset.valueType = type;
          input.type = type === "boolean" ? "checkbox" : ["number", "integer"].includes(type) ? "number" : type === "date" ? "date" : "text";
          if (input.type === "number") input.step = type === "integer" ? "1" : "any";
          if (type === "boolean") input.checked = config.settings[section][key]; else input.value = config.settings[section][key] ?? "";
          if (!["boolean", "optional", "date"].includes(type)) input.required = true;
          input.disabled = config.readonly;
          const markDirty = () => {state.dirty = true; state.saveError = ''; updateSaveState();};
          input.addEventListener("input", markDirty);
          input.addEventListener("change", markDirty);
        }
        field.append(title, input); if (hint) field.append(node("small", hint)); group.append(field);
      }
      $('settings-fields').append(group);
    }
    const roots = Object.fromEntries(config.sources.map(s => [s.name, s.root]));
    $('source-filter-section').hidden = false;
    $('source-filters').replaceChildren(...config.sources.map(source => {
      const card = node("article", null, "source-filter");
      const header = node("div", null, "source-filter-header");
      const title = node("div");
      title.append(node("strong", source.name), node("div", source.root, "source-filter-root"));
      const excluded = Array.isArray(source.exclude) ? source.exclude : [];
      const included = Array.isArray(source.include) ? source.include : [];
      header.append(title, tag(`${excluded.length} 条排除`, excluded.length ? "wait" : ""));
      const rules = node("div", null, "source-filter-rules");
      const includeGroup = node("div", null, "source-filter-group");
      includeGroup.append(node("span", "包含规则", "source-filter-label"));
      const includeList = node("div", null, "rule-list");
      if (included.length) includeList.append(...included.map(pattern => tag(pattern, "blue")));
      else includeList.append(node("span", "全部文件（未设置 include）", "source-filter-empty"));
      includeGroup.append(includeList);
      const excludeGroup = node("div", null, "source-filter-group");
      excludeGroup.append(node("span", "实际生效的排除规则", "source-filter-label"));
      const excludeList = node("div", null, "rule-list");
      if (excluded.length) excludeList.append(...excluded.map(pattern => tag(pattern, "wait")));
      else excludeList.append(node("span", "无排除规则", "source-filter-empty"));
      excludeGroup.append(excludeList);
      rules.append(includeGroup, excludeGroup);
      card.append(header, rules);
      return card;
    }));
    const blacklist = Array.isArray(config.blacklist) ? config.blacklist : [];
    $('blacklist-section').hidden = false;
    $('blacklist-count').textContent = `${blacklist.length} 条`;
    $('blacklist').replaceChildren(...(blacklist.length ? blacklist.map(path => {
      const item = node("div", null, "blacklist-item");
      item.append(tag("跳过", "bad"), node("code", path, "blacklist-path"));
      return item;
    }) : [node("span", "当前没有黑名单文件", "source-filter-empty")]));
    $('mapping-section').hidden = false;
    $('mappings').replaceChildren(...config.destinations.map(dest => {
      const item = node("div", null, "mapping");
      item.append(node("strong", `${dest.name}（${dest.remote}）`));
      for (const map of dest.maps) item.append(node("div", `${roots[map.source]} → ${dest.remote}:${map.remote_base}`, "mapping-line"));
      const mirrored = dest.missing_policy === "delete";
      const policyLine = node("div", null, "mapping-line");
      policyLine.append(tag(mirrored ? "镜像删除" : "保留远端", mirrored ? "blue" : "ok"),
        node("span", mirrored ? ` 本地删除时删除远端（confirm_delete=${dest.confirm_delete ? "true" : "false"}）` : " 本地删除时保留远端副本"));
      item.append(policyLine);
      const limits = [["bwlimit", "独立限速"], ["max_transfer", "独立传输预算"], ["max_duration", "独立时长上限"], ["timeout", "独立 HTTP 超时"], ["contimeout", "独立连接超时"]].filter(([key]) => dest[key] != null).map(([key, label]) => `${label}：${dest[key]}`);
      if (limits.length) item.append(node("div", limits.join("；"), "mapping-line"));
      return item;
    }));
    renderEffectiveConfig(config);
    updateSaveState();
  } catch (error) {notice(error.message); $('settings-loading').textContent = "配置读取失败，请点击重新载入或刷新页面。";}
}
const effectiveLabels = [["bwlimit", "上传限速"], ["max_transfer", "传输预算"], ["max_duration", "运行时长"], ["timeout", "HTTP 超时"], ["contimeout", "连接超时"]];
function renderEffectiveConfig(config) {
  const effective = config.effective;
  if (!effective) {$('effective-config-section').hidden = true; return;}
  $('effective-config-section').hidden = false;
  const labels = Object.fromEntries(effectiveLabels);
  const global = effective.general || {};
  const summary = node("div", null, "effective-global");
  summary.append(node("strong", "全局默认"));
  for (const [key, label] of effectiveLabels) summary.append(node("span", `${label}：${global[key] ?? "—"}`, "effective-pill"));
  const grid = node("div", null, "effective-grid");
  for (const dest of effective.destinations || []) {
    const card = node("article", null, "effective-card");
    const head = node("div", null, "effective-head");
    head.append(node("strong", dest.name));
    head.append(dest.overrides?.length ? tag("有目的地覆盖", "wait") : tag("继承全局", "ok"));
    card.append(head);
    const policyRow = node("div", null, "effective-row");
    policyRow.append(node("span", "删除策略"), node("code",
      dest.missing_policy === "delete" ? `镜像删除（confirm_delete=${dest.confirm_delete ? "是" : "否"}）` : "保留远端（keep）"));
    card.append(policyRow);
    for (const [key, label] of effectiveLabels) {
      const row = node("div", null, "effective-row");
      row.append(node("span", label), node("code", dest[key] ?? "—"));
      card.append(row);
    }
    if (dest.overrides?.length) card.append(node("p", `覆盖项：${dest.overrides.map(key => labels[key] || key).join("、")}`, "effective-note"));
    grid.append(card);
  }
  $('effective-config').replaceChildren(summary, grid);
}
async function changeTab(tab) {
  state.tab = tab;
  for (const name of ["overview", "history", "settings"]) $(name).hidden = name !== tab;
  for (const button of document.querySelectorAll('[data-tab]')) {const active = button.dataset.tab === tab; button.classList.toggle('active', active); if (active) button.setAttribute('aria-current', 'page'); else button.removeAttribute('aria-current');}
  $('page-title').textContent = {overview: "备份概览", history: "运行记录", settings: "配置"}[tab];
  if (window.location.hash !== `#${tab}`) history.replaceState(null, "", `#${tab}`);
  if (tab === 'settings' && !state.config) await loadConfig();
  const activeButton = document.querySelector(`[data-tab="${tab}"]`);
  if (activeButton && document.activeElement?.closest?.('[data-tab]')) activeButton.focus({preventScroll: true});
}
$('login-form').addEventListener('submit', async (event) => {event.preventDefault(); const button = event.submitter || $('login-form').querySelector('button[type="submit"]'); button.disabled = true; button.setAttribute("aria-busy", "true"); $('login-error').textContent = ''; $('token').setAttribute("aria-invalid", "false"); try {await api('/api/login', {token: $('token').value}); $('token').value = ''; state.authenticated = true; $('login').hidden = true; $('app').hidden = false; await refresh(); const initialTab = ["overview", "history", "settings"].includes(location.hash.slice(1)) ? location.hash.slice(1) : state.tab; if (initialTab !== state.tab) await changeTab(initialTab); else if (state.tab === 'settings') await loadConfig();} catch (error) {$('login-error').textContent = error.message; $('token').setAttribute("aria-invalid", "true"); $('token').focus();} finally {button.disabled = false; button.setAttribute("aria-busy", "false");}});
$('logout').onclick = async () => {try {await api('/api/logout', {}); signedOut();} catch (error) {notice(error.message);}};
$('refresh').onclick = refresh;
$('auto-refresh').onchange = schedule;
document.addEventListener('visibilitychange', () => {clearTimeout(state.timer); if (!document.hidden && state.authenticated && $('auto-refresh').checked) refresh();});
document.querySelectorAll('[data-tab]').forEach(b => b.onclick = () => changeTab(b.dataset.tab));
document.querySelector('.brand').onclick = event => {event.preventDefault(); changeTab('overview');};
$('show-history').onclick = () => changeTab('history');
$('history-filter').onchange = renderHistory;
$('close-dialog').onclick = () => $('run-dialog').close();
$('run-dialog').addEventListener('close', () => {const target = state.dialogReturnFocus; state.dialogReturnFocus = null; if (target?.isConnected) target.focus({preventScroll: true});});
$('run-dialog').addEventListener('click', event => {if (event.target === $('run-dialog')) $('run-dialog').close();});
$('run-dialog').addEventListener('cancel', event => {event.preventDefault(); $('run-dialog').close();});
$('reload-config').onclick = loadConfig;
$('settings-form').addEventListener('submit', async event => {
  event.preventDefault(); if (state.saving || !state.config) return;
  const settings = JSON.parse(JSON.stringify(state.config.settings));
  let invalid = false;
  document.querySelectorAll('[data-section]').forEach(input => {const type = input.dataset.valueType; const raw = input.value.trim(); const value = type === 'boolean' ? input.checked : ['integer', 'number'].includes(type) ? (raw === "" ? NaN : Number(raw)) : ['optional', 'date'].includes(type) && !raw ? null : raw; const badNumber = ['integer', 'number'].includes(type) && (!Number.isFinite(value) || !input.checkValidity()); if (badNumber) {input.setAttribute('aria-invalid', 'true'); invalid = true;} else {input.removeAttribute('aria-invalid'); settings[input.dataset.section][input.dataset.key] = value;}});
  if (invalid) {state.saveError = '请填写有效的数字后再保存'; updateSaveState(); notice(state.saveError); const firstInvalid = document.querySelector('[aria-invalid="true"]'); firstInvalid?.focus(); return;}
  state.saving = true; state.saveError = ''; updateSaveState(); let saved = false;
  try {state.config = await api('/api/config', {version: state.config.version, settings}); state.busy = state.config.busy; renderEffectiveConfig(state.config); state.dirty = false; state.saveError = ''; saved = true; notice('配置已保存，下一次任务生效。上一份配置已保留。');} catch (error) {state.saveError = error.message; notice(error.message);} finally {state.saving = false; updateSaveState(); if (saved && !state.busy) $('settings-state').textContent = '已保存，下一次任务生效';}
});
window.addEventListener('beforeunload', event => {if (state.dirty) {event.preventDefault(); event.returnValue = '';}});
window.addEventListener('hashchange', () => {if (state.authenticated && ["overview", "history", "settings"].includes(location.hash.slice(1))) changeTab(location.hash.slice(1));});
(async () => {try {await api('/api/config'); state.authenticated = true; $('login').hidden = true; $('app').hidden = false; await refresh(); const initialTab = ["overview", "history", "settings"].includes(location.hash.slice(1)) ? location.hash.slice(1) : "overview"; await changeTab(initialTab);} catch (_) {signedOut();}})();
