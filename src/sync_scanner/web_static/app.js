"use strict";
const $ = (id) => document.getElementById(id);
const state = {
  snapshot: null, statusFailed: false, config: null, route: {}, linkOrigin: null,
  filters: {destination: "all", command: "all", result: "all"},
  authenticated: false, authEpoch: 0, timer: null, fetching: false,
  refreshSeconds: 15, busy: false, dirty: false, loadingConfig: false,
  saving: false, configStale: false, configFeedback: "", configError: false, review: null,
  loadingReview: false, runRequest: 0, runView: null, limitFields: [], order: [], blacklist: [],
  policyEditor: null, policyFeedback: null
};
const count = (value) => value == null ? "—" : Number(value).toLocaleString("zh-CN");
const timestampFormat = new Intl.DateTimeFormat("zh-CN", {dateStyle: "short", timeStyle: "medium", hour12: false});
function date(value) {
  if (value == null || value === "") return "—";
  const stamp = new Date(typeof value === "number" ? value * 1000 : value);
  return Number.isFinite(stamp.getTime()) ? timestampFormat.format(stamp) : "—";
}
const bytes = (value) => {if (value == null) return "—"; let n = Number(value), i = 0; const units = ["B", "KiB", "MiB", "GiB", "TiB"]; while (n >= 1024 && i < 4) {n /= 1024; i++;} return `${n.toFixed(i ? 1 : 0)} ${units[i]}`;};
const node = (tag, text, cls) => {const el = document.createElement(tag); if (text != null) el.textContent = String(text); if (cls) el.className = cls; return el;};
const tag = (text, cls = "") => node("span", text, `tag ${cls}`);
const commandNames = {run: "备份任务", scan: "本地扫描", adopt: "接管已有备份", init: "初始化", verify: "备份校验", parity: "映射校验", "retry-reset": "重置重试", "approve-changes": "批准变更"};
const resultNames = {ok: "已完成", failed: "有未完成项", paused: "保护暂停", budget_exhausted: "达到预算", interrupted: "运行中断", running: "正在运行"};
const outcomeNames = {success: "已完成", partial: "部分完成", failed: "失败", skipped: "无待办"};
const failureReasons = {"HTTP 401": "认证失败", "HTTP 403": "访问被拒绝", "HTTP 413": "文件超过服务限制", "HTTP 429": "网盘限制请求频率", "HTTP 507": "网盘存储空间不足", "HTTP 503": "服务暂时不可用", "HTTP 504": "网关超时"};
function reasonText(value) {
  if (Object.hasOwn(failureReasons, value)) return `${failureReasons[value]}（${value}）`;
  return typeof value === "string" ? value.replace(/远端不存在或 size 不符$/, "远端缺失或大小不符") : value;
}
const panels = {overview: "overview-page", destinations: "destination-page", history: "history-page", run: "run-page", settings: "settings-page"};
const settingsGroups = {general: "常用与传输", rotation: "轮换规则", protection: "重试与保护", rules: "文件规则", deletion: "删除策略"};

function routeLink(text, href, cls = "text-button", key = href) {
  const link = node("a", text, cls);
  link.href = href;
  link.dataset.focusKey = key;
  return link;
}
const destinationHref = name => `#destinations/${encodeURIComponent(name)}`;
function eventQuery(page, kind, path) {
  const params = new URLSearchParams();
  if (page > 1) params.set("event_page", page);
  if (kind && kind !== "all") params.set("event_kind", kind);
  if (path) params.set("event_path", path);
  return params.toString() ? `?${params}` : "";
}
const runHref = (id, page = 1, kind, path) => `#runs/${encodeURIComponent(id)}${eventQuery(page, kind, path)}`;

function replaceStable(target, ...children) {
  if (target.childNodes.length === children.length && children.every((child, index) => child.isEqualNode(target.childNodes[index]))) return;
  const active = document.activeElement;
  const key = target.contains(active) ? active.dataset.focusKey : null;
  target.replaceChildren(...children);
  if (key) [...target.querySelectorAll("[data-focus-key]")].find(el => el.dataset.focusKey === key)?.focus({preventScroll: true});
}

function notice(text) {
  $('message').hidden = !text;
  if ($('message').textContent !== (text || "")) $('message').textContent = text || "";
}

function signedOut(message = "") {
  state.authEpoch++;
  state.authenticated = false;
  state.route = {};
  state.linkOrigin = null;
  state.snapshot = state.config = state.runView = state.review = null;
  state.limitFields = [];
  state.policyEditor = state.policyFeedback = null;
  for (const id of ["health-alerts", "ledger-summary", "history-trend", "rotation-preview"]) $(id).replaceChildren();
  $('blacklist-search').value = "";
  $('policy-confirmation').value = "";
  for (const id of ["policy-destination", "policy-confirm-name", "policy-current", "policy-preview-summary", "policy-feedback"]) $(id).textContent = "";
  state.blacklist = [];
  $('blacklist-input').value = "";
  showBlacklistError("");
  state.dirty = state.busy = state.saving = state.fetching = state.statusFailed = false;
  setRefreshing(false);
  state.loadingConfig = state.loadingReview = state.configError = state.configStale = false;
  state.settingsFocus = null;
  state.configFeedback = "";
  state.filters = {destination: "all", command: "all", result: "all"};
  clearTimeout(state.timer);
  if ($('config-review').open) $('config-review').close();
  if ($('deletion-policy-dialog').open) $('deletion-policy-dialog').close();
  for (const id of ["activity-status", "activity-body", "destination-rows", "destination-content", "recent-runs", "all-runs", "run-detail", "settings-fields", "destination-limits", "config-review-body", "source-filters", "blacklist", "mappings", "policy-list", "policy-preview-examples"]) $(id).replaceChildren();
  $('boot').hidden = $('app').hidden = true;
  $('login').hidden = false;
  $('token').value = "";
  setTokenVisibility(false);
  $('token').removeAttribute("aria-invalid");
  $('login-error').textContent = message;
  $('token').focus({preventScroll: true});
}

class ApiError extends Error {
  constructor(message, status = 0, code = "", field = "") {
    super(message);
    this.status = status;
    this.code = code;
    this.field = field;
  }
}

async function api(path, data) {
  const epoch = state.authEpoch;
  const options = {credentials: "same-origin", cache: "no-store"};
  if (data !== undefined) Object.assign(options, {method: "POST", headers: {"Content-Type": "application/json", "X-Scanner-Request": "1"}, body: JSON.stringify(data)});
  let response;
  try {response = await fetch(path, options);} catch (_) {throw new ApiError("无法连接控制台服务，请检查 NAS 和网络。");}
  const value = await response.json().catch(() => null);
  if (!response.ok) {
    if (response.status === 401 && path !== "/api/login" && state.authenticated && epoch === state.authEpoch) {
      signedOut(hasConfigDraft() ? "会话已过期，未保存的修改已丢弃。请重新登录。" : "会话已过期，请重新登录。");
    }
    throw new ApiError(value?.error || "控制台暂时无法处理请求。", response.status, value?.code, value?.field);
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new ApiError("服务响应不完整，请重试。", response.status, "INVALID_RESPONSE");
  return value;
}

function runStatus(run) {
  if (isCurrent(run) && state.statusFailed) return ["状态未知", "wait"];
  if (!run.complete) return isCurrent(run) ? ["正在运行", "info"] : ["未正常结束", "bad"];
  if (run.status === "budget_exhausted") return ["达到预算", ["warning", "error"].includes(run.severity) ? "bad" : "wait"];
  if (run.outcome && !["paused", "interrupted"].includes(run.status)) {
    const label = outcomeNames[run.outcome] || "未知";
    const tone = run.severity === "error" || run.outcome === "failed" ? "bad" : run.severity === "warning" || run.outcome === "partial" ? "wait" : "ok";
    return [label, tone];
  }
  return [resultNames[run.status] || run.status || "未知", run.status === "ok" ? "ok" : "bad"];
}
const isCurrent = run => !!(state.snapshot?.current?.running && !run.complete && state.snapshot.current.id === run.id);
const latestBackup = data => data.history.find(run => run.command === "run" && !isCurrent(run));

function reportedTotal(reports, key) {
  if (!reports.length || reports.some(report => !Number.isFinite(report?.[key]))) return null;
  return reports.reduce((sum, report) => sum + report[key], 0);
}

function renderRotation(data) {
  const rotation = data.rotation, dests = data.destinations;
  const order = rotation.order || dests.map(d => d.name);
  const scheduled = rotation.scheduled_destination;
  const index = order.indexOf(scheduled);
  const upcoming = !rotation.enabled ? [] : index < 0 ? order : [...order.slice(index + 1), ...order.slice(0, index)];
  const today = $('today-destination');
  replaceStable(today, scheduled ? routeLink(scheduled, destinationHref(scheduled), "today-link") : document.createTextNode(rotation.enabled ? "轮换尚未开始" : "全部目的地"));
  $('today-note').textContent = rotation.enabled && !scheduled ? `${rotation.start_date} 开始` : "";
  $('rotation-note').textContent = rotation.enabled ? `${rotation.date} · UTC${rotation.utc_offset}` : "未启用轮换";
  replaceStable($('rotation'), ...upcoming.map((name, position) => {
    const step = node("li", null, "rotation-step");
    const day = scheduled ? ["明天", "后天"][position] || `${position + 1} 天后` : `第 ${position + 1} 顺位`;
    const link = routeLink("", destinationHref(name), "rotation-link");
    link.append(node("span", day, "day"), node("strong", name));
    step.append(link);
    return step;
  }));
}

function since(stamp, now) {
  if (!Number.isFinite(stamp)) return "时间未知";
  const seconds = now - stamp;
  if (seconds < 0) return date(stamp);
  if (seconds < 60) return "刚刚";
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} 小时前`;
  return `${Math.floor(seconds / 86400)} 天前`;
}

function evidenceLabel(entry, check) {
  if (check) {
    if (entry.result === "failed") {
      if (entry.checked === 0 && entry.error?.includes("没有可校验")) return "无可抽查记录";
      if (entry.error?.includes("远端不存在或 size 不符") || entry.error?.includes("SHA-256 不符")) return "抽查发现差异";
      return entry.checked == null ? "抽查未完成" : "抽查失败";
    }
    if (entry.result === "passed") return entry.downloaded ? "抽查通过" : "元数据通过";
    return "结果不明";
  }
  if (["paused", "interrupted", "budget_exhausted"].includes(entry.status)) return resultNames[entry.status];
  return outcomeNames[entry.outcome] || "结果不明";
}

function evidenceLink(entry, check = false) {
  if (!entry) return node("span", "无可见记录", "muted small");
  const label = evidenceLabel(entry, check);
  const tone = entry.result === "failed" || entry.outcome === "failed" ? "bad" : entry.outcome === "partial" ? "wait" : "";
  const link = entry.id ? routeLink("", runHref(entry.id), "evidence") : node("span", null, "evidence");
  link.append(tag(label, tone), node("small", since(entry.time, state.snapshot.now)));
  link.title = date(entry.time);
  return link;
}

function renderHealth(data) {
  const alerts = [];
  const add = (title, text, action, tone = "bad") => {
    const row = node("div", null, `health-alert ${tone}`), copy = node("div");
    copy.append(node("strong", title));
    if (text) copy.append(node("p", text));
    row.append(copy);
    if (action) row.append(action);
    alerts.push(row);
  };
  const guard = data.ledger?.change_guard;
  if (!data.ledger && !data.busy) {
    add("账本不可用，无法判断待传状态", "先核对 NAS 上的账本路径。首次部署须初始化并接管；已有备份请先核对账本备份。", null, "wait");
  } else if (guard?.latched) {
    const paused = data.history.find(run => run.status === "paused" || run.change_guard?.latched);
    add("变更保护已暂停备份", "先核对本地文件和变更报告，再从 NAS 决定是否批准。调整阈值不会解除暂停。",
      routeLink("查看暂停原因", paused ? runHref(paused.id) : "#history"));
  }
  for (const {name} of data.destinations) {
    const evidence = data.destination_history?.[name] || {}, check = evidence.verification;
    const report = data.ledger?.destinations[name], gate = report?.retry_destination;
    if (check?.result === "failed") {
      add(`${name} · ${evidenceLabel(check, true)}${check.checked && check.failed ? ` ${count(check.failed)} 项` : ""}`,
        `${date(check.time)}${check.error ? ` · ${reasonText(check.error)}` : ""}`,
        routeLink(check.id ? "查看校验记录" : "查看抽查结果", check.id ? runHref(check.id) : destinationHref(name)));
    }
    if (!guard?.latched && report) {
      if (gate?.state === "stopped" || report.retry_stopped) {
        const sample = report.retry_files?.find(file => file.state === "stopped");
        add(`${name} · ${gate?.state === "stopped" ? "网盘已停止重试" : `${count(report.retry_stopped)} 个文件停止重试`}`,
          reasonText(gate?.state === "stopped" ? gate.reason : sample?.reason) || "排除故障后，在 NAS 重置重试。", routeLink("查看失败原因", destinationHref(name)));
      } else if (report.blocked) {
        add(`${name} · 待验证或接管`, "先在 NAS 核对路径映射与接管记录。", routeLink("查看目的地", destinationHref(name)), "wait");
      } else if (gate?.state === "waiting" || report.retry_waiting) {
        const due = gate?.state === "waiting" ? gate.next_retry_at : report.next_retry_at;
        add(`${name} · ${gate?.state === "waiting" ? reasonText(gate.reason) || "网盘冷却中" : `${count(report.retry_waiting)} 个文件等待重试`}`,
          due ? `${date(due)} 后允许重试` : "", routeLink("查看重试状态", destinationHref(name)), "wait");
      } else if (evidence.backup?.outcome === "failed") {
        add(`${name} · 最近备份${evidenceLabel(evidence.backup)}`, date(evidence.backup.time), routeLink("查看运行详情", runHref(evidence.backup.id)));
      }
    }
  }
  const last = latestBackup(data);
  if (last && !guard?.latched && !alerts.some(row => row.querySelector("a")?.hash === runHref(last.id))) {
    if (runStatus(last)[1] === "bad" && !runDestinations(last).some(name => data.ledger?.destinations[name]?.retry_stopped)) {
      add(`最近备份${runStatus(last)[0]}`, last.error || "核对错误和受影响文件。", routeLink("查看运行详情", runHref(last.id)));
    } else if (last.outcome === "partial" && !alerts.length) {
      add(`最近备份${runStatus(last)[0]}`, last.status === "budget_exhausted" ? "剩余文件留待后续任务。" : "仍有项目未完成。", routeLink("查看运行详情", runHref(last.id)), "wait");
    }
  }
  replaceStable($('health-alerts'), ...alerts);
}

function renderMetrics(data) {
  const destinations = data.destinations || [];
  const reports = data.ledger?.destinations || {};
  const reportValues = destinations.map(dest => reports[dest.name]);
  const pending = reportedTotal(reportValues, "pending"), deletable = reportedTotal(reportValues, "deletable");
  const waiting = reportedTotal(reportValues, "retry_waiting"), stopped = reportedTotal(reportValues, "retry_stopped");
  const totals = [["已备份副本", reportedTotal(reportValues, "ok")], ["待传副本", pending], ["文件等待重试", waiting], ["文件停止重试", stopped]];
  if (deletable) totals.push(["待删远端", deletable]);
  replaceStable($('ledger-summary'), ...totals.map(([label, value]) => {
    const item = node("span", label);
    item.append(node("strong", count(value)));
    return item;
  }));
}
function taskProgress(active, now) {
    const content = [];
    const activity = active?.activity || {};
    const names = {starting: "任务正在启动", scanning: "正在扫描本地文件", adopting: "正在接管已有备份", checking: "正在校验路径映射", verifying: "正在校验备份", approving: "正在核对变更", resetting: "正在重置重试", uploading: "正在上传", deleting: "正在删除远端副本", waiting: "等待下次重试", finished: "正在完成任务"};
    const stage = names[activity.phase] || "备份或维护任务正在运行";
    const message = activity.phase === "waiting" ? `下次可重试：${date(activity.next_retry_at)}`
      : activity.phase === "uploading" ? `源目录：${activity.source || "—"}，第 ${activity.batch || "—"} 批`
      : activity.phase === "deleting" ? `已删除 ${count(activity.deleted)} 个远端副本，剩余 ${count(activity.delete_deferred)} 个`
      : "运行期间仍可查看状态，暂不能保存配置。";
    const title = activity.destination ? `${stage} · ${activity.destination}` : stage;
    content.push(node("p", message));
    const stats = active?.stats;
    if (stats && activity.phase === "uploading") {
      const stamp = typeof stats.time === "number" ? stats.time : Date.parse(stats.time) / 1000;
      const stale = !Number.isFinite(stamp) || now - stamp > 90;
      const metrics = node("div", null, "activity-metrics");
      for (const [label, value] of [["本批传输计数", bytes(stats.bytes)], [stale ? "上报速率" : "当前速率", stats.speed == null ? "—" : `${bytes(stats.speed)}/s`], ["本批完成文件", count(stats.transfers)]]) {
        const item = node("div", label); item.append(node("strong", value)); metrics.append(item);
      }
      content.push(metrics);
      if (stats.files?.[0]?.name) content.push(node("p", `${stale ? "上报文件" : "当前文件"}：${stats.files[0].name}`));
      content.push(node("p", `进度上报 ${date(stats.time)}${stale ? " · 实时速率未知" : ""}`, "small"));
    }
    return {title, content};
}

function renderActivity(data) {
  const panel = $('activity'), last = latestBackup(data);
  const running = data.current?.running && !state.statusFailed;
  panel.classList.toggle("live", !!running);
  let title, content = [];
  if (state.statusFailed) {
    title = "连接中断，当前任务状态未知";
  } else if (running) {
    ({title, content} = taskProgress(data.current, data.now));
    if (data.current?.id) content.push(routeLink("查看当前任务", runHref(data.current.id)));
  } else if (data.busy) {
    title = "任务正在启动或结束，进度尚未确认";
    content.push(node("span", "NAS 正在访问账本，页面尚未收到当前任务阶段。", "muted small"));
  } else {
    const stamp = last?.finished_at || last?.started_at;
    title = last ? `最近备份：${since(stamp, data.now)}` : "保留记录中未见备份";
    if (last) content.push(routeLink(`${runDestinations(last).join("、")} ${runStatus(last)[0]}`, runHref(last.id)));
    content.push(node("span", data.ledger?.change_guard?.latched ? "保护暂停" : "当前无运行任务", "muted small"));
  }
  if ($('activity-status').textContent !== title) $('activity-status').textContent = title;
  replaceStable($('activity-body'), ...content);
}

function destinationStatus(data, report) {
  if (!report) return ["尚无统计", ""];
  if (data.ledger.change_guard?.latched) return ["保护暂停", "bad"];
  if (report.blocked) return ["待验证 / 接管", "wait"];
  if (report.retry_destination?.state === "stopped") return ["网盘停止重试", "bad"];
  if (report.retry_stopped) return ["文件停止重试", "bad"];
  if (report.retry_destination?.state === "waiting") return ["网盘冷却中", "wait"];
  if (report.retry_waiting) return ["文件等待重试", "wait"];
  if (report.pending == null) return ["尚无统计", ""];
  if (report.pending) return ["有待传文件", ""];
  return ["账本无待传", "ok"];
}

function ledgerTime(data) {
  return data.ledger_at ? `${data.stale || state.statusFailed ? "上次账本统计" : "账本统计于"} ${date(data.ledger_at)}` : "暂无账本统计";
}

function showDestinationPlaceholder(message) {
  const row = node("tr", null, "destination-placeholder"), cell = node("td", message, "empty");
  row.setAttribute("role", "row");
  cell.setAttribute("role", "cell");
  cell.colSpan = 6;
  row.append(cell);
  replaceStable($('destination-rows'), row);
}

function orderedDestinations(data) {
  const rank = dest => {
    const history = data.destination_history?.[dest.name];
    if (history?.verification?.result === "failed" || history?.backup?.outcome === "failed") return 0;
    const tone = destinationStatus(data, data.ledger?.destinations[dest.name])[1];
    return tone === "bad" ? 0 : tone === "wait" ? 1 : 2;
  };
  return [...data.destinations].sort((left, right) => rank(left) - rank(right));
}

function renderDestinations(data) {
  $('ledger-time').textContent = ledgerTime(data);
  if (!data.destinations.length) {
    showDestinationPlaceholder("还没有备份目的地，请在 NAS 上配置。");
    return;
  }
  replaceStable($('destination-rows'), ...orderedDestinations(data).map(dest => {
    const report = data.ledger?.destinations[dest.name];
    const history = data.destination_history?.[dest.name];
    const row = node("tr"), identity = node("th", null, "destination-name"), status = node("td", null, "destination-status");
    row.setAttribute("role", "row");
    identity.scope = "row";
    identity.setAttribute("role", "rowheader");
    identity.append(routeLink(dest.name, destinationHref(dest.name), "destination-link"));
    status.setAttribute("role", "cell");
    status.append(tag(...destinationStatus(data, report)));
    row.append(identity, status);
    for (const [label, value] of [["最近备份", evidenceLink(history?.backup)], ["最近抽查", evidenceLink(history?.verification, true)],
      ["待传副本", count(report?.pending)], ["停止重试", count(report?.retry_stopped)]]) {
      const cell = node("td", null, typeof value === "string" ? "destination-count" : "destination-evidence"), caption = node("span", label, "cell-label");
      cell.setAttribute("role", "cell");
      caption.setAttribute("aria-hidden", "true");
      cell.append(caption, value);
      row.append(cell);
    }
    return row;
  }));
}

function retryDetails(report) {
  const files = Array.isArray(report?.retry_files) ? report.retry_files : [];
  if (!files.length && !report?.retry_stopped && !report?.retry_waiting) return null;
  const block = node("section", null, "retry-samples");
  const labels = {ready: "允许重试", waiting: "等待重试", stopped: "停止重试"};
  const list = node("ul");
  const sorted = [...files].sort((left, right) => Number(right.state === "stopped") - Number(left.state === "stopped"));
  for (const file of sorted) {
    const row = node("li");
    row.append(node("code", [file.source, file.path].filter(Boolean).join(" / ") || "路径未知"),
      node("span", `${labels[file.state] || "状态未知"} · 尝试 ${count(file.attempts)} 次 · ${reasonText(file.reason) || "原因未记录"}`));
    if (file.state === "waiting" && file.next_retry_at) row.append(node("small", `${date(file.next_retry_at)} 后允许重试`, "muted"));
    list.append(row);
  }
  const stopped = sorted.filter(file => file.state === "stopped");
  const hint = stopped.some(file => file.reason === "HTTP 413") ? "先核对网盘的单文件大小限制。" : "";
  if (report.retry_stopped) block.append(node("p", `${hint}排除故障后，在 NAS 重置该目的地的重试状态，再预演核对。`, "error"));
  if (sorted.length) {
    const total = Number(report.retry_waiting || 0) + Number(report.retry_stopped || 0);
    const shown = sorted.filter(file => ["waiting", "stopped"].includes(file.state)).length;
    block.append(node("h3", `重试样本 · ${sorted.length} 条`), list);
    if (total > shown) block.append(node("p", `等待或停止的文件仅展示 ${shown} / ${count(total)} 条`, "muted small"));
  }
  return block;
}

function destinationEvidence(history, name) {
  const block = node("div", null, "destination-history");
  for (const [label, entry, check] of [["最近备份", history?.backup, false], ["最近抽查", history?.verification, true]]) {
    const item = node("div");
    item.append(node("span", label, "muted small"), evidenceLink(entry, check));
    block.append(item);
  }
  if (name) {
    const check = history?.verification, issue = history?.verification_issue;
    if (history?.success) block.append(node("p", `上次成功或无待办：${date(history.success.time)}`, "small muted"));
    if (check) block.append(node("p", `${date(check.time)} 抽查 ${count(check.checked)} 项，通过 ${count(check.passed)} 项，下载比对通过 ${count(check.downloaded)} 项。`, "small"));
    if (issue) {
      const warning = node("div", null, "notice");
      const older = issue.time < check.time;
      warning.append(node("strong", `${older ? "此前" : "最近"}抽查异常 · ${date(issue.time)}`),
        node("p", reasonText(issue.error) || "核对 NAS 校验记录。"));
      if (older) warning.append(node("p", "后续随机样本不一定包含原异常文件，请单独复核。"));
      if (issue.id) warning.append(routeLink("查看异常记录", runHref(issue.id)));
      block.append(warning);
    }
    const guide = node("details", null, "recovery-guide");
    guide.dataset.destination = name;
    const previous = $('destination-content').querySelector('.recovery-guide');
    guide.open = previous?.dataset.destination === name && previous.open;
    guide.append(node("summary", "恢复核对"), node("p", `从 ${name} 的远端映射下载一个已知文件到新目录，不覆盖源文件。核对大小和 SHA-256，并实际打开文件。`),
      node("p", "元数据抽查不能证明内容一致。旧版本恢复依赖独立快照或版本备份。", "muted small"),
      routeLink("查看历次抽查", historyHref({destination: name, command: "verify", result: "all"})));
    block.append(guide);
  }
  return block;
}

function renderDestinationPage() {
  const target = $('destination-content'), data = state.snapshot, name = state.route.name;
  if (!data) {
    replaceStable(target, node("p", state.statusFailed ? "无法读取目的地，请刷新状态。" : "正在读取目的地…", "empty"));
    return;
  }
  const selected = name ? data.destinations.find(dest => dest.name === name) : null;
  if (name && !selected) {
    const empty = node("div", null, "empty");
    empty.append(node("p", "找不到此目的地，请在目的地列表核对名称"), routeLink("查看目的地列表", "#destinations"));
    replaceStable(target, empty);
    return;
  }
  if (!data.destinations.length) {
    replaceStable(target, node("p", "尚无目的地，请先在 NAS 配置备份目的地", "empty"));
    return;
  }
  const list = node("div", null, selected ? "destination-list single" : "destination-list");
  for (const dest of selected ? [selected] : orderedDestinations(data)) {
    const report = data.ledger?.destinations[dest.name], card = node("article", null, "destination-card");
    const heading = node("div", null, "destination-heading");
    const title = node("h2", selected ? "账本状态" : null);
    if (!selected) title.append(routeLink(dest.name, destinationHref(dest.name), "destination-link"));
    heading.append(title, tag(...destinationStatus(data, report)));
    if (data.rotation.scheduled_destination === dest.name) heading.append(tag("今日目标", "info"));
    const identity = node("div");
    identity.append(heading);
    if (!selected) identity.append(node("p", `删除策略 · ${policyNames[dest.missing_policy]}`, "muted small"));
    const gate = report?.retry_destination;
    if (gate?.reason && gate.state !== "ready") identity.append(node("p", reasonText(gate.reason), "muted"));
    if (selected && gate?.state === "stopped") identity.append(node("p", "先核对网盘账号、权限和可用空间，排除故障后在 NAS 重置重试。", "error"));
    const due = gate?.state === "waiting" ? gate.next_retry_at : report?.next_retry_at;
    if (due) identity.append(node("p", `${date(due)} 后允许重试`, "muted"));
    card.append(identity);
    const retries = selected && retryDetails(report);
    if (retries) card.append(retries);
    card.append(destinationEvidence(data.destination_history?.[dest.name], selected?.name));
    const metrics = node("dl", null, "destination-metrics");
    for (const [label, key] of [["已备份", "ok"], ["待传", "pending"], ["等待重试", "retry_waiting"], ["停止重试", "retry_stopped"], ...(selected ? [["待删远端", "deletable"], ["已删除", "deleted"]] : [])]) {
      const metric = node("div");
      metric.append(node("dt", label), node("dd", count(report?.[key])));
      metrics.append(metric);
    }
    card.append(metrics);
    if (selected) card.append(routeLink("查看此目的地的运行记录", historyHref({destination: dest.name, command: "all", result: "all"})));
    if (selected) {
      card.append(deletionPolicySection(dest, data.readonly));
      const roots = new Map(data.sources.map(source => [source.name, source.root]));
      const mapping = node("section", null, "run-section");
      mapping.append(node("h3", "路径映射"));
      for (const entry of dest.maps) mapping.append(node("p", `${roots.get(entry.source) || entry.source} → ${dest.remote}:${entry.remote_base}`, "mapping-line"));
      card.append(mapping);
      const effective = data.effective?.destinations.find(value => value.name === dest.name);
      if (effective) {
        const limits = node("section", null, "run-section");
        limits.append(node("h3", "已保存的传输限制"));
        for (const [key, label] of effectiveLabels) {
          const row = node("div", null, "effective-row");
          row.append(node("span", label), node("code", formattedLimit(key, effective[key])), tag(effective.overrides.includes(key) ? "独立设置" : "继承全局"));
          limits.append(row);
        }
        limits.append(routeLink("前往传输设置", "#settings/general"));
        card.append(limits);
      }
    }
    list.append(card);
  }
  replaceStable(target, node("p", ledgerTime(data), "muted small"), list);
  if (selected && state.route.openPolicy) {
    state.route.openPolicy = false;
    history.replaceState(history.state, "", destinationHref(name));
    openDeletionPolicy(name);
  }
}

const deletionPolicyEndpoint = "/api/config/deletion-policy";
const policyNames = {keep: "保留远端", delete: "镜像删除"};
const policyAction = readonly => readonly ? "查看删除策略" : "修改删除策略";
const viewingDestination = name => state.route.page === "destinations" && state.route.name === name;

function deletionPolicyTag(policy) {
  return tag(policyNames[policy], policy === "delete" ? "wait" : "ok");
}

function deletionPolicyLink(destination, readonly) {
  const link = routeLink(readonly ? "查看" : "修改", `${destinationHref(destination.name)}?panel=deletion-policy`);
  link.setAttribute("aria-label", `${policyAction(readonly)}：${destination.name}`);
  link.setAttribute("aria-haspopup", "dialog");
  return link;
}

function deletionPolicySection(destination, readonly) {
  const section = node("section", null, "policy-summary");
  const heading = node("div", null, "policy-heading");
  const action = policyAction(readonly), control = node("button", action);
  control.type = "button";
  control.setAttribute("aria-label", `${action}：${destination.name}`);
  control.setAttribute("aria-haspopup", "dialog");
  control.setAttribute("aria-controls", "deletion-policy-dialog");
  control.dataset.focusKey = `deletion-policy:${destination.name}`;
  control.onclick = () => openDeletionPolicy(destination.name);
  heading.append(node("h3", "删除策略"), deletionPolicyTag(destination.missing_policy), control);
  section.append(heading);
  if (state.policyFeedback?.destination === destination.name) {
    const feedback = node("p", state.policyFeedback.message, "notice info");
    feedback.setAttribute("role", "status");
    section.append(feedback);
  }
  return section;
}

function updatePolicyControls() {
  const editor = state.policyEditor, dialog = $('deletion-policy-dialog');
  if (!editor || !dialog.open) return;
  const {view, selection, loading, saving, stale, error} = editor;
  if (!saving && !viewingDestination(editor.destination)) {
    dialog.close();
    return;
  }
  const enabling = view?.policy === "keep" && selection === "delete";
  const readonly = !!(view?.readonly || state.snapshot?.readonly);
  const busy = !!(view?.busy || state.busy);
  const draft = hasConfigDraft();
  const previewReady = !!(view?.preview && view.preview_token && view.guard_enabled && !view.blocking_reason && !stale);
  const confirmation = $('policy-confirmation');
  const blocked = !view || readonly || busy || draft || loading || saving || stale || state.loadingConfig || state.saving;
  dialog.setAttribute("aria-busy", String(loading || saving));
  $('policy-options').hidden = !view;
  $('policy-options').disabled = readonly || draft || loading || saving;
  $('policy-preview').hidden = !enabling;
  $('policy-preview-examples').hidden = stale;
  $('policy-preview-summary').textContent = stale ? "候选预览已失效，请重新读取策略。"
    : view?.preview ? `当前账本中有 ${count(view.preview.count)} 个删除候选文件。` : "当前没有可供确认的候选预览。";
  $('policy-confirm-field').hidden = !enabling || !previewReady || readonly;
  confirmation.readOnly = loading || saving;
  if (!enabling || confirmation.value === editor.destination || !confirmation.value) {
    confirmation.removeAttribute("aria-invalid");
    $('policy-confirm-error').hidden = true;
  }
  $('policy-save').hidden = readonly;
  $('policy-save').disabled = blocked || selection === view.policy || (enabling && (!previewReady || confirmation.value !== editor.destination));
  $('policy-save').classList.toggle("policy-danger", enabling);
  $('policy-save').textContent = enabling ? "保存镜像删除策略" : "保存策略";
  $('policy-cancel').disabled = saving;
  $('policy-cancel').textContent = readonly ? "关闭" : "取消";
  $('policy-reload').hidden = !error && !stale && !busy && !(enabling && view.guard_enabled && !previewReady);
  $('policy-reload').disabled = loading || saving;
  const message = saving ? "正在保存删除策略…" : loading ? "正在读取删除策略…" : error
    || (readonly ? "当前服务为只读模式，不能修改策略。" : busy ? "任务正在运行，结束后请重新读取策略再保存。"
      : draft ? "设置有未保存的草稿。请先回到设置保存或放弃草稿，再修改删除策略。"
      : enabling && !view.guard_enabled ? "请先在设置中开启并保存异常变更保护。这里不会自动开启保护。"
      : enabling ? view.blocking_reason || (!previewReady ? "无法核对删除候选，请重新读取策略。" : "") : "");
  const feedback = $('policy-feedback');
  feedback.hidden = !message;
  feedback.className = `notice${error && !loading && !saving ? " error" : loading || saving ? " info" : ""}`;
  if (feedback.textContent !== message) feedback.textContent = message;
}

async function loadDeletionPolicy() {
  const editor = state.policyEditor;
  if (!editor || editor.loading || editor.saving) return;
  const reloadFocused = document.activeElement === $('policy-reload');
  editor.loading = true;
  editor.error = "";
  updatePolicyControls();
  try {
    const query = new URLSearchParams({destination: editor.destination});
    const view = await api(`${deletionPolicyEndpoint}?${query}`);
    if (state.policyEditor !== editor || !$('deletion-policy-dialog').open) return;
    if (view.destination !== editor.destination || !Object.hasOwn(policyNames, view.policy) || typeof view.version !== "string") {
      throw new ApiError("无法确认当前删除策略，请重新读取。");
    }
    if (!editor.view || editor.selection === editor.view.policy) editor.selection = view.policy;
    editor.view = view;
    editor.stale = false;
    state.busy = view.busy;
    $('policy-current').textContent = `已保存：${policyNames[view.policy]}`;
    $('policy-keep').checked = editor.selection === "keep";
    $('policy-delete').checked = editor.selection === "delete";
    $('policy-confirmation').value = "";
    $('policy-preview-examples').replaceChildren(...(view.preview?.examples || []).map(example => {
      const item = node("li");
      item.append(node("strong", example.source), document.createTextNode(" / "), node("code", example.path));
      return item;
    }));
  } catch (error) {
    if (state.policyEditor === editor) {editor.error = error.message; editor.stale = true;}
  } finally {
    editor.loading = false;
    if (state.policyEditor === editor && $('deletion-policy-dialog').open) {
      updateSaveState();
      if (reloadFocused) {
        const next = !$('policy-reload').hidden ? $('policy-reload') : $('policy-options').disabled ? $('policy-cancel')
          : $(editor.selection === "delete" ? "policy-delete" : "policy-keep");
        next.focus({preventScroll: true});
      }
    }
  }
}

function openDeletionPolicy(destination) {
  const dialog = $('deletion-policy-dialog');
  if (dialog.open || !viewingDestination(destination)) return;
  state.policyEditor = {destination, view: null, selection: "keep", loading: false, saving: false, stale: false, error: ""};
  $('policy-destination').textContent = $('policy-confirm-name').textContent = destination;
  $('policy-current').textContent = $('policy-confirmation').value = "";
  dialog.showModal();
  $('policy-cancel').focus();
  loadDeletionPolicy();
}

async function saveDeletionPolicy(event) {
  event.preventDefault();
  const editor = state.policyEditor, dialog = $('deletion-policy-dialog');
  if (!editor || !dialog.open || $('policy-save').disabled) return;
  const {destination, view, selection: policy} = editor, payload = {destination, version: view.version, policy};
  if (policy === "delete") Object.assign(payload, {preview_token: view.preview_token, confirmation: $('policy-confirmation').value});
  editor.saving = true;
  editor.error = "";
  updateSaveState();
  try {
    const config = await requestConfig(deletionPolicyEndpoint, payload);
    if (state.policyEditor !== editor || !dialog.open) return;
    state.policyFeedback = {destination, message: "删除策略已保存，下一次备份任务生效。"};
    state.busy = config.busy;
    if (state.config && !hasConfigDraft()) {
      renderConfig(config);
      setConfigFeedback("");
    }
    if (state.snapshot) {
      state.snapshot = {...state.snapshot, destinations: config.destinations, effective: config.effective, stale: true};
      if (state.route.page === "destinations") renderDestinationPage();
    }
    dialog.close();
    refresh();
  } catch (error) {
    if (state.policyEditor !== editor || !dialog.open) return;
    editor.stale = error.status === 409 || error.status === 403;
    editor.error = `${error.message}${editor.stale ? " 请重新读取策略；启用镜像删除前需再次核对候选并输入目的地名称。" : ""}`;
  } finally {
    editor.saving = false;
    if (state.policyEditor === editor) {
      updateSaveState();
      if (editor.error && dialog.open) ($('policy-reload').hidden ? $('policy-feedback') : $('policy-reload')).focus();
    }
  }
}

const runDestinations = run => [...new Set([...Object.keys(run.destinations || {}), ...(run.selected_destinations || run.activity?.destinations || [])])];

function renderRuns(target, runs) {
  const recent = target === $('recent-runs');
  if (!runs.length) {
    let message;
    if (!state.snapshot) message = state.statusFailed ? "无法读取运行记录，请刷新状态。" : "正在读取运行记录…";
    else if (recent || !state.snapshot.history.length) message = "还没有运行记录。NAS 执行任务后，结果会显示在这里。";
    else message = "没有符合条件的记录，可调整或清除筛选";
    replaceStable(target, node("p", message, "empty"));
    return;
  }
  replaceStable(target, ...runs.map(run => {
    const [label, cls] = runStatus(run);
    const row = routeLink("", runHref(run.id), "run-row", `run:${run.id}`);
    const info = node("div", null, "run-info");
    const command = commandNames[run.command] || run.command || "任务";
    const names = runDestinations(run).join("、");
    const reports = run.complete ? Object.values(run.destinations || {}) : [];
    const uploaded = reportedTotal(reports, "uploaded");
    const when = date(run.started_at);
    info.append(node("strong", command), node("small", when));
    row.append(info);
    const counts = [];
    if (uploaded !== null) counts.push(`上传 ${count(uploaded)} 个文件`);
    for (const [key, title] of [["checked", "抽查"], ["downloaded", "下载比对通过"], ["failed", "失败"], ["deleted", "删除"], ["delete_failed", "删除失败"]]) {
      const total = reportedTotal(reports, key);
      if (total || (key === "checked" && total === 0)) counts.push(`${title} ${count(total)}`);
    }
    const detail = node("div", names || "—", "value"), transfer = node("div", null, "value");
    if (counts.length) detail.append(node("small", counts.join(" · ")));
    const totalBytes = reportedTotal(reports, "bytes");
    if (totalBytes !== null) transfer.append(bytes(totalBytes));
    if (run.elapsed != null) transfer.append(node("small", `耗时 ${Math.round(run.elapsed)} 秒`));
    const summary = node("div", null, "run-summary");
    summary.append(detail, transfer);
    row.append(summary);
    row.append(tag(label, cls));
    return row;
  }));
}

function historyHref(filters) {
  const query = new URLSearchParams(Object.entries(filters).filter(([, value]) => value !== "all")).toString();
  return query ? `#history?${query}` : "#history";
}

function filterOptions(select, options, selected, allLabel) {
  const choices = new Map(options);
  if (selected !== "all" && !choices.has(selected)) choices.set(selected, selected);
  const entries = [["all", allLabel], ...choices].map(([key, label]) => new Option(label, key));
  replaceStable(select, ...entries);
  if (select.value !== selected) select.value = selected;
}

function renderHistory() {
  const data = state.snapshot, runs = data?.history || [], filters = state.filters;
  const destinations = new Set([...(data?.destinations || []).map(dest => dest.name), ...runs.flatMap(runDestinations)]);
  filterOptions($('history-destination'), [...destinations].map(name => [name, name]), filters.destination, "全部目的地");
  filterOptions($('history-command'), Object.entries(commandNames), filters.command, "全部任务类型");
  $('history-filter').value = filters.result;
  const matches = runs.filter(run => {
    if (filters.destination !== "all" && !runDestinations(run).includes(filters.destination)) return false;
    if (filters.command !== "all" && run.command !== filters.command) return false;
    if (filters.result === "attention") return runStatus(run)[1] === "bad" || run.severity === "warning";
    if (filters.result === "partial") return run.outcome === "partial";
    if (filters.result === "noop") return run.outcome === "skipped";
    if (filters.result === "ok") return runStatus(run)[0] === "已完成";
    if (filters.result === "running") return !state.statusFailed && isCurrent(run);
    return filters.result === "all" || run.status === filters.result;
  });
  const filtered = Object.values(filters).some(value => value !== "all");
  $('clear-filters').hidden = !filtered;
  const caption = !data ? "" : filtered ? `筛选结果 ${count(matches.length)} / ${count(runs.length)} 条` : `共 ${count(runs.length)} 条记录`;
  if ($('history-count').textContent !== caption) $('history-count').textContent = caption;
  renderRuns($('all-runs'), matches);
  renderRuns($('recent-runs'), runs.slice(0, 4));
  if (matches.length < 2) { $('history-trend').replaceChildren(); return; }
  const recent = matches.slice(0, 20).reverse(), trend = node("div", null, "trend-track"), totals = new Map();
  for (const run of recent) {
    const [label, tone] = runStatus(run);
    totals.set(label, (totals.get(label) || 0) + 1);
    const mark = routeLink("", runHref(run.id), `trend-mark ${tone}`, `trend:${run.id}`);
    mark.title = `${date(run.started_at)} · ${commandNames[run.command] || run.command} · ${runDestinations(run).join("、")} · ${label}`;
    mark.setAttribute("aria-label", mark.title);
    trend.append(mark);
  }
  const stats = [...totals].map(([label, total]) => `${label} ${total}`).join(" · ");
  replaceStable($('history-trend'), node("p", `最近 ${recent.length} 次（旧到新） · ${stats}`), trend);
}
const runMetricLabels = {
  planned: "计划", planned_bytes: "计划字节", uploaded: "已上传", bytes: "传输计数", deletable: "计划删除",
  failed: "失败", deferred: "延后", remaining: "剩余", pending: "待传", missing: "本地缺失",
  deleted: "已删除", delete_failed: "删除失败", delete_deferred: "删除延后", delete_skipped: "删除跳过",
  retries: "重试文件", retry_batches: "重试批次", retry_waiting: "等待重试", retry_stopped: "停止重试",
  ready: "可重试", oversized: "超限文件", large_files: "大文件", checked: "已校验", passed: "通过",
  downloaded: "下载比对通过", remote_only: "远端独有", matched: "匹配", local_only: "本地独有",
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
function runMetricGrid(values, all = false) {
  const grid = node("div", null, "run-metrics");
  for (const [key, label] of Object.entries(runMetricLabels)) {
    if (!(key in values) || values[key] == null || values[key] === "") continue;
    if (!all && !values[key] && !["scanned", "uploaded", "checked", "passed", "downloaded"].includes(key)) continue;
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
function renderRunDetails(detail) {
  const body = $('run-detail'), summary = detail.summary, activity = detail.activity;
  const command = summary.command || activity.command;
  setPageTitle(commandNames[command] || command || "运行详情");
  $('page-subtitle').textContent = `开始于 ${date(summary.started_at || activity.started_at)}`;
  body.replaceChildren();
  const result = node("section", null, "run-result");
  const complete = !!(summary.status || summary.outcome);
  const current = !complete && isCurrent(detail);
  const status = summary.status || (current ? "running" : !complete && state.snapshot && !state.statusFailed ? "interrupted" : "");
  const [label, tone] = complete ? runStatus({...summary, complete: true}) : state.statusFailed ? ["状态未知", "wait"]
    : current ? ["正在运行", "info"] : state.snapshot ? ["未正常结束", "bad"] : ["尚无结束摘要", ""];
  const reports = Object.values(summary.destinations || {}), remaining = reportedTotal(reports, "remaining");
  const nextSteps = {
    budget_exhausted: `本次达到预算，${remaining ? `剩余 ${count(remaining)} 个待传副本` : "未处理项"}留待后续任务。`,
    paused: "核对受影响的源目录和变更报告，再从 NAS 决定是否批准。",
    failed: command === "verify" ? "核对异常文件和远端映射；后续随机抽查可能不包含原文件。" : "先核对失败原因和受影响的文件。",
    interrupted: "检查 NAS 上的任务日志，确认中断原因。"
  };
  const results = node("div", null, "run-dest-head"), progress = node("div", null, "run-progress");
  results.append(node("h2", "运行结果"), tag(label, tone));
  if (summary.elapsed != null) results.append(node("span", `耗时 ${Math.round(summary.elapsed)} 秒`, "muted"));
  if (complete) result.append(results);
  else if (!current) progress.append(tag(label, tone));
  result.append(progress);
  if (nextSteps[status]) result.append(node("p", nextSteps[status]));
  if (summary.status === "budget_exhausted" && ["warning", "error"].includes(summary.severity)) {
    result.append(node("p", "本次同时有未解决错误，请查看下方失败和重试明细。", "notice"));
  }
  for (const message of [summary.error, ...(summary.warnings || []), ...(summary.change_guard?.reasons || [])].filter(Boolean)) {
    result.append(node("p", message, "notice"));
  }
  body.append(result);

  if (Object.keys(summary.change_guard?.sources || {}).length) {
    const guard = node("section", null, "run-section");
    guard.append(node("h2", "异常变更保护"));
    appendSourceSummary(guard, summary.change_guard.sources);
    body.append(guard);
  }

  const hasIssues = dest => dest.errors?.length || dest.retry_files?.length || dest.failed || dest.delete_failed || dest.blocked;
  const destinations = Object.entries(summary.destinations || {}).sort(([, left], [, right]) => Number(!!hasIssues(right)) - Number(!!hasIssues(left)));
  for (const [name, dest] of destinations) {
    const card = node("section", null, "run-dest");
    const head = node("div", null, "run-dest-head");
    const heading = node("h2");
    heading.append(routeLink(name, destinationHref(name)));
    head.append(heading);
    if (dest.blocked) head.append(tag("已阻止", "bad"));
    if (dest.paused) head.append(tag("保护暂停", "bad"));
    if (dest.budget_exhausted) head.append(tag("达到预算", "wait"));
    const gate = dest.retry_destination;
    if (gate?.state === "waiting") head.append(tag("网盘冷却中", "wait"));
    if (gate?.state === "stopped") head.append(tag("网盘停止重试", "bad"));
    card.append(head);
    const errors = [...new Set([gate?.reason, ...dest.errors].filter(Boolean))];
    if (errors.length) {
      card.append(node("p", reasonText(errors[0]), "error"));
      if (errors.length > 1) {
        const more = node("details", null, "run-errors"), list = node("ul");
        more.append(node("summary", `其余错误样本 · ${errors.length - 1} 条`), list);
        for (const message of errors.slice(1)) list.append(node("li", reasonText(message)));
        card.append(more);
      }
    }
    const due = gate?.next_retry_at || dest.next_retry_at;
    if (due) card.append(node("p", `任务结束时记录：${date(due)} 后允许重试`, "small muted"));
    const retries = retryDetails(dest);
    if (retries) card.append(retries);
    card.append(runMetricGrid(dest));
    if (command === "verify") card.append(node("p", "抽查核对远端文件和大小；仅下载比对通过的文件核对过 SHA-256。", "small muted"));
    const details = node("details", null, "run-details");
    details.append(node("summary", "全部统计与按源明细"), runMetricGrid(dest, true));
    if (Object.keys(dest.sources || {}).length) appendSourceSummary(details, dest.sources);
    card.append(details);
    body.append(card);
  }
  const selected = summary.rotation?.selected_destinations || activity.destinations;
  if (!destinations.length && selected?.length) result.append(node("p", `本次目的地：${selected.join("、")}`, "small muted"));
  const grid = runMetricGrid(summary, true);
  if (grid.childElementCount || Object.keys(summary.sources || {}).length) {
    const scan = node("details", null, "run-section");
    scan.append(node("summary", "运行总计与扫描明细"), grid);
    appendSourceSummary(scan, summary.sources);
    body.append(scan);
  }
  const process = node("details", null, "run-section");
  process.open = !!state.runView?.process.open;
  process.append(node("summary", "运行编号与 DSM 调度"), node("code", summary.run_id || detail.id));
  if (complete) {
    const policies = {native: "原始退出码", off: "关闭常规通知", failure: "仅失败", issues: "所有未完成项"};
    process.append(node("p", `任务退出码 ${summary.exit_code ?? "未记录"} · 调度退出码 ${summary.process_exit_code ?? "未记录"}`),
      node("p", `退出策略：${policies[summary.exit_policy] || "未记录"}。通知规则和送达情况以 DSM 为准。`, "small muted"));
  }
  body.append(process);
  const section = node("section", null, "run-section run-events");
  const filters = node("form", null, "event-filters"), kind = node("select"), path = node("input");
  kind.setAttribute("aria-label", "文件事件类型");
  for (const [key, name] of [["all", "全部事件"], ["error", "失败"], ["ok", "传输成功"], ["deleted", "已删除"]]) kind.add(new Option(name, key));
  path.type = "search";
  path.maxLength = 512;
  path.placeholder = "文件名或路径";
  path.setAttribute("aria-label", "事件文件路径");
  const search = node("button", "筛选"), clear = node("button", "清除", "quiet-button");
  clear.type = "button";
  filters.append(kind, path, search, clear);
  filters.onsubmit = event => {
    event.preventDefault();
    location.hash = runHref(detail.id, 1, kind.value, path.value);
  };
  clear.onclick = () => {
    kind.value = "all";
    path.value = "";
    location.hash = runHref(detail.id);
    path.focus();
  };
  const note = node("p", "", "muted small"), events = node("ol", null, "run-event-list");
  note.tabIndex = -1;
  note.setAttribute("role", "status");
  const pager = node("div", null, "event-pager");
  const newer = node("button", "较新"), older = node("button", "更早");
  for (const [button, delta] of [[newer, -1], [older, 1]]) {
    button.type = "button";
    button.addEventListener("click", () => {
      const view = state.runView;
      if (button.getAttribute("aria-disabled") !== "true") location.hash = runHref(detail.id, view.page + delta, view.eventKind, view.eventPath);
    });
  }
  pager.append(newer, older);
  section.append(node("h2", "文件事件"), filters, note, pager, events);
  body.append(section);
  state.runView = {id: detail.id, page: 1, summary, complete, current, progress, process, section, note, pager, events, newer, older, kind, path, search, clear};
}

function renderRunEvents(detail) {
  const view = state.runView;
  view.page = detail.event_page;
  if (view.eventKind !== state.route.eventKind || view.eventPath !== state.route.eventPath) {
    view.kind.value = view.eventKind = state.route.eventKind;
    view.path.value = view.eventPath = state.route.eventPath;
  }
  const filtered = view.eventKind !== "all" || view.eventPath;
  const total = filtered ? `匹配 ${count(detail.event_total)} / ${count(detail.event_available)}` : `共 ${count(detail.event_total)}`;
  const caption = `全部可读事件 · ${total} 条 · 第 ${detail.event_page} / ${detail.event_pages} 页${detail.event_truncated ? " · 早期事件已截断" : ""}`;
  if (view.note.textContent !== caption) view.note.textContent = caption;
  view.pager.hidden = detail.event_pages <= 1;
  view.newer.setAttribute("aria-disabled", String(!detail.event_has_newer));
  view.older.setAttribute("aria-disabled", String(!detail.event_has_older));
  const entries = detail.events.map(event => {
    const item = node("li", null, "event");
    item.append(tag(reasonText(event.message), event.kind === "error" ? "bad" : "ok"), node("code", event.path), node("small", date(event.time)));
    return item;
  });
  if (!entries.length) entries.push(node("li", filtered ? "没有符合条件的事件" : "本次运行尚无文件事件", "empty"));
  replaceStable(view.events, ...entries);
}

async function loadRun(id, page) {
  const request = ++state.runRequest, epoch = state.authEpoch;
  const {eventKind, eventPath} = state.route;
  const sameRun = state.runView?.id === id, body = $('run-detail');
  if (!sameRun) {
    state.runView = null;
    setPageTitle("运行详情");
    $('page-subtitle').textContent = "正在读取运行记录…";
    body.replaceChildren();
  }
  const busy = state.runView?.section || body;
  busy.setAttribute("aria-busy", "true");
  try {
    const detail = await api(`/api/runs/${encodeURIComponent(id)}${eventQuery(page, eventKind, eventPath)}`);
    if (request !== state.runRequest || epoch !== state.authEpoch) return;
    const prev = state.runView;
    const focused = prev && ["newer", "older", "kind", "path", "search", "clear"].find(key => document.activeElement === prev[key]);
    const processFocus = prev?.process.contains(document.activeElement);
    if (!prev || !sameValue(prev.summary, detail.summary) || (!prev.complete && isCurrent(detail) !== prev.current)) renderRunDetails(detail);
    const view = state.runView;
    if (view.current) {
      const {title, content} = taskProgress(detail, state.snapshot.now);
      if (state.statusFailed) replaceStable(view.progress, node("p", "连接中断，当前进度未知。"));
      else replaceStable(view.progress, node("h2", title), ...content);
    }
    renderRunEvents(detail);
    if (prev && view !== prev && prev.eventKind === eventKind && prev.eventPath === eventPath) {
      view.kind.value = prev.kind.value;
      view.path.value = prev.path.value;
    }
    if (focused && view !== prev) (view.pager.hidden && view.pager.contains(view[focused]) ? view.note : view[focused]).focus({preventScroll: true});
    if (processFocus && view !== prev) view.process.querySelector("summary").focus({preventScroll: true});
    if (state.route.restore) {
      restoreOpener(state.route.restore);
      state.route.restore = null;
    }
    if (page !== detail.event_page) {
      history.replaceState(history.state, "", runHref(id, detail.event_page, eventKind, eventPath));
      state.route.eventPage = detail.event_page;
    }
  } catch (error) {
    if (request !== state.runRequest || epoch !== state.authEpoch) return;
    if (state.runView) {
      const view = state.runView;
      view.note.textContent = `${error.message} 当前事件未更新。`;
      if (view.current) view.progress.replaceChildren(node("p", "无法更新任务进度，请刷新重试。"));
      history.replaceState(history.state, "", runHref(id, view.page, view.eventKind, view.eventPath));
      Object.assign(state.route, {eventPage: view.page, eventKind: view.eventKind, eventPath: view.eventPath});
    } else {
      $('page-subtitle').textContent = "无法读取运行记录";
      const retry = node("button", "重新读取");
      retry.type = "button";
      retry.onclick = () => loadRun(id, page);
      body.replaceChildren(node("p", error.message, "notice"), retry);
    }
  } finally {
    if (request === state.runRequest) busy.setAttribute("aria-busy", "false");
  }
}

const refreshControl = $('auto-refresh');
const refreshStorageKey = "sync-scanner.refresh-interval";

function restoreRefreshInterval(value) {
  refreshControl.value = [...refreshControl.options].some(option => option.value === value) ? value : "default";
  schedule();
}

function schedule() {
  clearTimeout(state.timer);
  if (!state.authenticated || document.hidden || refreshControl.value === "off") return;
  const seconds = refreshControl.value === "default" ? state.refreshSeconds : Number(refreshControl.value);
  state.timer = setTimeout(refresh, seconds * 1000);
}

function setRefreshing(busy) {
  const button = $('refresh');
  button.setAttribute("aria-busy", String(busy));
  button.lastElementChild.textContent = busy ? "刷新中…" : "刷新状态";
}

async function refresh(manual = false) {
  if (state.fetching || !state.authenticated || document.hidden) {schedule(); return;}
  const epoch = state.authEpoch, base = state.config;
  state.fetching = true;
  setRefreshing(true);
  try {
    const data = await api('/api/status');
    if (epoch !== state.authEpoch) return;
    state.snapshot = data;
    state.statusFailed = false;
    state.busy = data.busy;
    const seconds = Number(data.refresh_seconds);
    if (seconds > 0 && seconds !== state.refreshSeconds) {
      state.refreshSeconds = seconds;
      refreshControl.options[0].textContent = `${seconds} 秒`;
    }
    setServiceStatus(data.readonly ? "只读模式" : "已连接", "ok");
    renderHealth(data); renderMetrics(data); renderRotation(data); renderActivity(data); renderDestinations(data); renderHistory();
    if (state.config) updateSettingContext();
    if (state.route.page === "destinations") renderDestinationPage();
    if (data.note) notice(data.note);
    else if (data.stale && data.busy) notice("任务正在运行，账本统计保留上次结果；当前阶段和传输信息继续更新。");
    else if (data.stale && data.ledger_at) notice("账本有变化，当前仍显示上次统计。");
    else notice("");
    $('updated').textContent = `上次刷新 ${date(data.now)}`;
    if (base && base === state.config && data.config_version && data.config_version !== base.version && !state.saving && !state.loadingConfig) {
      state.configStale = true;
      if (state.route.page === "settings" && !hasConfigDraft() && !state.review && !state.loadingReview) loadConfig();
    }
    updateSaveState();
    if (state.route.page === "run" && (manual || (state.runView && !state.runView.complete))) {
      await loadRun(state.route.id, state.route.eventPage);
    }
  } catch (error) {
    if (epoch !== state.authEpoch) return;
    state.statusFailed = true;
    if (state.config) updateSettingContext();
    setServiceStatus(error.status ? "状态读取失败" : "连接失败", "bad");
    notice(state.snapshot ? `${error.message} 当前显示 ${date(state.snapshot.now)} 的状态，请稍后刷新。` : error.message);
    if (state.snapshot) {
      renderActivity(state.snapshot);
      renderHistory();
      if (state.runView?.current) state.runView.progress.replaceChildren(node("p", "连接中断，当前进度未知。"));
      $('ledger-time').textContent = ledgerTime(state.snapshot);
      $('updated').textContent = `上次成功读取 ${date(state.snapshot.now)}`;
    } else {
      $('activity').className = "activity wait";
      $('activity-status').textContent = "暂时无法读取任务状态";
      replaceStable($('activity-body'), node("p", "检查 NAS 服务和网络，再刷新状态"));
      $('today-destination').textContent = "未读取";
      $('today-note').textContent = "刷新状态后查看今日目的地。";
      showDestinationPlaceholder("无法读取目的地状态，请刷新状态。");
      renderHistory();
    }
    if (state.route.page === "destinations") renderDestinationPage();
  } finally {
    if (epoch === state.authEpoch) {
      state.fetching = false;
      setRefreshing(false);
      schedule();
    }
  }
}
const fieldGroups = [
  {section: "general", title: "常用备份设置", fields: [
    ["bwlimit", "上传限速", "text", "可按目的地单独设置"],
    ["upload_order", "上传顺序", "select", "同一源目录内有大量小文件积压时，可优先处理大文件。", {path: "按相对路径", size_desc: "大文件优先"}],
    ["max_transfer", "传输预算", "text", "包含失败重传计数"],
    ["max_duration", "运行时长", "text", "包含重试等待"],
    ["max_file_size", "单文件上限", "optional", "留空表示不限制"],
    ["log_keep", "运行日志保留数", "integer", "按运行次数保留。运行记录页最多展示最近 50 次。"]
  ]},
  {section: "general", title: "高级传输", fields: [
    ["checkers", "文件检查并发数", "integer", "rclone 可同时检查的文件数。"],
    ["tpslimit", "每秒请求数", "number"], ["batch_size", "每批文件数", "integer"],
    ["timeout", "HTTP 超时", "text"], ["contimeout", "连接超时", "text"],
    ["low_level_retries", "rclone 低层重试", "integer", "启用递增重试时建议设为 1"]
  ]},
  {section: "retry", title: "失败重试", fields: [["enabled", "启用递增重试", "boolean"], ["max_attempts", "最多尝试次数", "integer", "1 至 100 次，包含首次尝试"], ["initial_delay", "首次等待", "text"], ["max_delay", "最长基础等待", "text"], ["multiplier", "等待增长倍数", "number"], ["jitter", "随机延时比例", "number"], ["wait_in_run", "本次任务内等待", "boolean"]]},
  {section: "rotation", title: "每日轮换", fields: [["enabled", "启用轮换", "boolean"], ["start_date", "首个目的地起始日", "date"], ["utc_offset", "固定 UTC 时差", "text"], ["destinations", "轮换顺序", "order", "上下调整顺序，保存后按起始日期重新计算"]]},
  {section: "change_guard", title: "异常变更保护", fields: [["enabled", "启用异常检查", "boolean"], ["max_affected_files", "修改或消失数上限", "integer"], ["max_affected_ratio", "受影响比例上限", "number"], ["min_affected_files", "比例检查最小文件数", "integer"]]}
];
const effectiveLabels = [["bwlimit", "上传限速"], ["max_transfer", "传输预算"], ["max_duration", "运行时长"], ["timeout", "HTTP 超时"], ["contimeout", "连接超时"]];
const settingsPanel = section => ["retry", "change_guard"].includes(section) ? "protection" : section;
const hasConfigDraft = () => state.dirty || $('blacklist-input').value !== "";
const blacklistRemovalWarning = "移除排除项后，文件可能重新进入上传队列；在启用镜像删除的目的地，也可能重新成为删除候选。";
const sameValue = (left, right) => JSON.stringify(left) === JSON.stringify(right);
const sizeUnits = {B: "B", K: "KiB", M: "MiB", G: "GiB", T: "TiB", P: "PiB", E: "EiB"};
const timeUnits = {s: "秒", m: "分钟", h: "小时", d: "天", w: "周", ms: "毫秒", us: "微秒", "µs": "微秒", ns: "纳秒", "": "组合"};
const limitUnits = key => ["bwlimit", "max_transfer", "max_file_size"].includes(key) ? sizeUnits
  : ["timeout", "contimeout", "max_duration", "initial_delay", "max_delay"].includes(key) ? timeUnits : null;
const percentage = key => ["jitter", "max_affected_ratio"].includes(key);
function shiftDecimal(value, places) {
  const [digits, power = 0] = String(value).split("e");
  return Number(`${digits}e${Number(power) + places}`);
}

function limitParts(key, value) {
  const raw = String(value ?? "").trim();
  if (limitUnits(key) === sizeUnits) {
    const match = /^(\d+(?:\.\d+)?)\s*([KMGTPE]?)(?:I?B)?$/i.exec(raw);
    return match ? [match[1], match[2].toUpperCase() || "B"] : [raw, "M"];
  }
  const match = /^(\d+(?:\.\d+)?)(ns|us|µs|ms|s|m|h|d|w)?$/.exec(raw);
  return match ? [match[1], match[2] || "s"] : [raw, ""];
}

function unitLabel(key, unit) {
  return limitUnits(key)[unit] + (key === "bwlimit" ? "/s" : "");
}

function formattedLimit(key, value) {
  if (value == null || value === "") return "未设置";
  const [amount, unit] = limitParts(key, value);
  return unit ? `${amount} ${unitLabel(key, unit)}` : amount;
}

function setLimit(input, value) {
  [input.value, input.unit.value] = limitParts(input.dataset.key, value);
}

function limitControl(input, label) {
  const key = input.dataset.key, group = node("div", null, "quantity"), unit = node("select");
  input.unit = unit;
  input.inputMode = "decimal";
  unit.id = `${input.id}-unit`;
  unit.setAttribute("aria-label", `${label}单位`);
  for (const code of Object.keys(limitUnits(key))) unit.add(new Option(unitLabel(key, code), code));
  setLimit(input, input.value);
  input.addEventListener("input", () => {
    const raw = input.value.trim();
    if (/[a-z]$/i.test(raw)) {
      const [amount, code] = limitParts(key, raw);
      if (amount !== raw || !code) unit.value = code;
    }
  });
  input.addEventListener("blur", () => {
    if (/[a-z]$/i.test(input.value.trim()) && !fieldIssue(input)) setLimit(input, input.value);
  });
  unit.onchange = () => {
    showFieldError(input, fieldIssue(input));
    markDirty();
  };
  group.append(input, unit);
  return group;
}

function limitText(input, previous) {
  const raw = input.value.trim();
  if (!raw) return null;
  if (!input.unit) return raw;
  const key = input.dataset.key;
  const value = /^\d+(?:\.\d+)?$/.test(raw) ? raw + input.unit.value : raw;
  return previous != null && sameValue(limitParts(key, value), limitParts(key, previous)) ? previous : value;
}

async function requestConfig(path = '/api/config', payload) {
  const config = await api(path, payload);
  const strings = values => Array.isArray(values) && values.every(value => typeof value === "string");
  const hasSettings = fieldGroups.every(({section, fields}) => fields.every(([key]) => Object.hasOwn(config.settings?.[section] || {}, key)))
    && strings(config.settings?.rotation?.destinations) && strings(config.blacklist);
  const hasMappings = Array.isArray(config.sources) && config.sources.every(source => typeof source?.name === "string")
    && Array.isArray(config.destinations) && config.destinations.every(dest => typeof dest?.name === "string"
      && Array.isArray(dest.maps) && dest.maps.every(map => typeof map?.source === "string"));
  const hasLimits = config.effective?.general && Array.isArray(config.effective.destinations) && config.effective.destinations.every(dest => dest && strings(dest.overrides));
  if (!hasSettings || !hasMappings || !hasLimits || typeof config.version !== "string" || !config.version
      || typeof config.busy !== "boolean" || typeof config.readonly !== "boolean" || typeof config.rollback_available !== "boolean") {
    throw new ApiError("收到的配置不完整，请重新读取。", 200, "INVALID_RESPONSE");
  }
  return config;
}

function setConfigFeedback(text, error = false) {
  state.configFeedback = text;
  state.configError = error;
  updateSaveState();
}

function updateSaveState() {
  const {config, busy, loadingConfig, loadingReview, saving, dirty} = state, readonly = config?.readonly;
  $('settings-form').setAttribute("aria-busy", state.saving ? "true" : "false");
  const unavailable = !config || saving || loadingConfig || loadingReview || state.policyEditor?.saving;
  const canWrite = !unavailable && !busy && !readonly;
  const draft = hasConfigDraft();
  const access = readonly ? "只读模式。要修改配置，请在 NAS 上使用可写模式启动控制台。"
    : busy ? "任务正在运行。可以编辑草稿，任务结束后即可保存。" : "";
  $('settings-access').hidden = !config || !access;
  if ($('settings-access').textContent !== access) $('settings-access').textContent = access;
  $('save-bar').classList.toggle("is-dirty", draft && !readonly);
  $('policy-draft').hidden = !draft;
  $('policy-list').querySelectorAll('a').forEach(link => {
    link.textContent = readonly || draft ? "查看" : "修改";
    link.setAttribute("aria-label", `${policyAction(readonly || draft)}：${link.parentElement.firstElementChild.textContent}`);
  });
  $('blacklist').querySelectorAll('button').forEach(button => {button.disabled = saving || loadingConfig || !!readonly;});
  $('settings-form').querySelectorAll('fieldset').forEach(group => {group.disabled = saving || loadingConfig || !!readonly;});
  $('reload-config').disabled = saving || loadingConfig || loadingReview;
  $('reload-config').textContent = draft ? "放弃草稿" : "重新载入";
  $('save-config').disabled = !canWrite || !dirty;
  $('save-config').hidden = !!readonly;
  $('rollback-config').hidden = !config?.rollback_available || !!readonly || draft;
  $('rollback-config').disabled = !canWrite || draft || !config?.rollback_available;
  $('confirm-config-review').disabled = state.review?.merge ? unavailable || state.review.choices.some(choice => !choice.select.value) : !canWrite;
  $('cancel-config-review').disabled = saving;
  if ($('config-review').open && !saving && state.review && !state.review.merge) {
    $('config-review-status').textContent = busy ? "任务正在运行，结束后可确认保存。" : state.configStale ? "配置已更新，请核对最新值。" : "";
    $('confirm-config-review').textContent = state.configStale ? "核对最新配置" : state.review.rollback ? "恢复配置" : "保存配置";
  }
  const feedback = saving ? "正在处理配置…" : loadingConfig ? "正在读取配置…" : loadingReview ? "正在读取上一版本…"
    : state.configError ? state.configFeedback : readonly ? "当前服务为只读模式" : busy && dirty ? "任务运行中，草稿尚未保存"
    : state.configStale ? (hasConfigDraft() ? "需要核对服务器上的配置。检查变更时会核对最新值并保留草稿。" : "配置已更新，可重新载入查看。")
    : state.configFeedback || (dirty ? "有未保存的修改" : hasConfigDraft() ? "填写的路径还未添加到草稿" : "没有未保存的修改");
  if ($('settings-state').textContent !== feedback) $('settings-state').textContent = feedback;
  $('settings-state').classList.toggle("error", state.configError && !unavailable);
  updatePolicyControls();
}

function markDirty(event) {
  const input = event?.target;
  if (input?.getAttribute("aria-invalid") === "true") showFieldError(input, fieldIssue(input));
  updateLimitFields();
  updateSettingContext();
  state.dirty = Object.keys(readConfigDraft(false)).length > 1 || !!$('settings-fields').querySelector('input[type=date]:invalid');
  setConfigFeedback("");
}

function rotationOrder(id, labelId) {
  const control = node("div");
  control.id = id;
  control.setAttribute("role", "group");
  control.setAttribute("aria-labelledby", labelId);
  const draw = () => {
    control.replaceChildren(...state.order.map((name, index) => {
      const line = node("div", null, "order-item");
      line.append(node("span", name));
      for (const [text, delta] of [["↑", -1], ["↓", 1]]) {
        const next = index + delta, button = node("button", text);
        button.type = "button";
        button.dataset.destination = name;
        button.dataset.direction = String(delta);
        button.setAttribute("aria-label", `${name}${delta < 0 ? "上移" : "下移"}`);
        button.disabled = next < 0 || next >= state.order.length;
        button.onclick = () => {
          [state.order[index], state.order[next]] = [state.order[next], state.order[index]];
          draw();
          const controls = [...control.querySelectorAll("button:not(:disabled)")].filter(item => item.dataset.destination === name);
          (controls.find(item => item.dataset.direction === String(delta)) || controls[0])?.focus();
          markDirty();
        };
        line.append(button);
      }
      return line;
    }));
  };
  draw();
  return control;
}

function settingField(section, values, [key, label, type, hint, choices]) {
  const field = node("div", null, "field"), id = `${section}-${key}`;
  const title = node(type === "order" ? "span" : "label", label);
  let input;
  if (type === "order") {
    title.id = `${id}-label`;
    input = rotationOrder(id, title.id);
  } else {
    title.htmlFor = id;
    if (choices) {
      input = node("select");
      for (const [value, text] of Object.entries(choices)) input.add(new Option(text, value));
    } else {
      input = node("input");
      input.type = type === "boolean" ? "checkbox" : ["number", "integer"].includes(type) ? "number" : type === "date" ? "date" : "text";
    }
    input.id = id;
    Object.assign(input.dataset, {section, key, valueType: type});
    if (input.type === "number") {
      input.step = type === "integer" ? "1" : "any";
      const bounds = {max_attempts: [1, 100], jitter: [0, 100], multiplier: [1, 10], max_affected_ratio: [0, 100], max_affected_files: [0]};
      const [min, max] = bounds[key] || [type === "integer" ? 1 : 0];
      input.min = min;
      if (max !== undefined) input.max = max;
    }
    if (type === "boolean") input.checked = values[key];
    else input.value = percentage(key) ? shiftDecimal(values[key], 2) : values[key] ?? "";
    input.required = !["boolean", "optional", "date"].includes(type);
  }
  if (percentage(key)) title.textContent += "（%）";
  field.append(title, limitUnits(key) ? limitControl(input, label) : input);
  if (type !== "order") input.addEventListener(choices ? "change" : "input", markDirty);
  if (hint) {
    const helper = node("small", hint);
    helper.id = `${id}-hint`;
    input.setAttribute("aria-describedby", helper.id);
    field.append(helper);
  }
  return field;
}

function destinationLimitEditor(config) {
  state.limitFields = [];
  const section = $('destination-limits');
  const heading = node("div", null, "section-title");
  heading.append(node("h2", "目的地独立限额"));
  section.replaceChildren(heading, node("p", "未覆盖的值继承全局。传输预算和时长同时受全局及目的地上限约束。", "muted section-note"));
  for (const [index, dest] of config.destinations.entries()) {
    const group = node("details", null, "destination-limit"), summary = node("summary", dest.name);
    const controls = node("fieldset");
    controls.setAttribute("aria-label", `${dest.name} 的独立限额`);
    const countLabel = node("span", "", "limit-summary");
    summary.append(countLabel);
    group.append(summary, controls);
    for (const [key, label] of effectiveLabels) {
      const row = node("div", null, "limit-row"), title = node("label", label);
      const mode = node("select"), input = node("input"), current = node("small");
      mode.id = `limit-mode-${index}-${key}`;
      input.id = `limit-value-${index}-${key}`;
      input.dataset.key = key;
      current.id = `limit-hint-${index}-${key}`;
      title.htmlFor = mode.id;
      mode.setAttribute("aria-label", `${dest.name} ${label}方式`);
      input.setAttribute("aria-label", `${dest.name} ${label}独立值`);
      input.setAttribute("aria-describedby", current.id);
      mode.append(new Option("继承全局", "inherit"), new Option("独立设置", "override"));
      mode.value = dest[key] == null ? "inherit" : "override";
      input.value = dest[key] ?? config.settings.general[key];
      input.required = true;
      const quantity = limitControl(input, `${dest.name} ${label}`);
      let override = dest[key];
      mode.addEventListener("change", event => {
        if (mode.value === "inherit") override = limitText(input);
        else setLimit(input, override || limitText($(`general-${key}`)));
        showFieldError(input, "");
        markDirty(event);
      });
      input.addEventListener("input", markDirty);
      row.append(title, mode, quantity, current);
      controls.append(row);
      state.limitFields.push({name: dest.name, label, key, mode, input, current, countLabel});
    }
    section.append(group);
  }
}

function updateLimitFields() {
  const overrides = new Map();
  for (const field of state.limitFields) {
    const {key, input, current, countLabel} = field, inherits = field.mode.value === "inherit";
    const global = limitText($(`general-${key}`));
    input.unit.disabled = input.disabled = inherits;
    if (inherits) setLimit(input, global);
    input.placeholder = inherits ? "" : "独立值";
    const notes = [];
    if (!overrides.has(countLabel)) overrides.set(countLabel, []);
    if (!inherits) {
      notes.push(`全局：${formattedLimit(key, global)}`);
      overrides.get(countLabel).push(`${field.label} ${formattedLimit(key, limitText(input))}`);
    }
    if (field.saved != null && (inherits || limitText(input, field.saved) !== field.saved)) notes.push(`已保存：${formattedLimit(key, field.saved)}`);
    current.textContent = notes.join(" · ");
  }
  for (const [element, values] of overrides) element.textContent = values.length ? values.join(" · ") : "与全局一致";
}

function applySettingsGroup() {
  const group = state.route.group || "general";
  $('settings-form').hidden = !state.config || (group === "deletion" && !hasConfigDraft());
  $('settings-nav').querySelectorAll("[data-settings-nav]").forEach(link => {
    if (link.dataset.settingsNav === group) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  $('settings-page').querySelectorAll("[data-settings-panel]").forEach(section => {
    section.hidden = !state.config || section.dataset.settingsPanel !== group;
  });
}

const validOffset = value => /^[+-](?:(?:0\d|1[0-3]):[0-5]\d|14:00)$/.test(value);

function rotationTarget(rotation, day) {
  if (!rotation.enabled) return "全部目的地";
  const {utc_offset: offset, start_date: start, destinations} = rotation;
  if (!validOffset(offset) || !start || !destinations.length || !state.snapshot) return "待确认";
  const minutes = (Number(offset.slice(1, 3)) * 60 + Number(offset.slice(4))) * (offset[0] === "-" ? -1 : 1);
  const today = Math.floor((state.snapshot.now + minutes * 60) / 86400);
  const elapsed = today + day - Date.parse(`${start}T00:00:00Z`) / 86400000;
  return elapsed < 0 ? "尚未开始" : destinations[elapsed % destinations.length] || "待确认";
}

function updateSettingContext() {
  for (const section of ["retry", "change_guard"]) {
    const enabled = $(`${section}-enabled`);
    enabled.closest("fieldset").querySelector(".disabled-note").hidden = enabled.checked;
  }
  const saved = state.config.settings.rotation;
  const draft = {enabled: $("rotation-enabled").checked, start_date: $("rotation-start_date").value,
    utc_offset: $("rotation-utc_offset").value.trim(), destinations: state.order};
  const table = node("table", null, "rotation-comparison"), head = table.createTHead().insertRow(), body = table.createTBody();
  for (const title of ["轮换日", "已保存", "草稿"]) head.append(node("th", title));
  for (const [day, label] of ["今天", "明天", "后天"].entries()) {
    const row = body.insertRow(), before = rotationTarget(saved, day), after = rotationTarget(draft, day);
    row.append(node("th", label), node("td", before), node("td", after, before === after ? "" : "changed"));
  }
  const note = state.statusFailed || !state.snapshot ? "NAS 时间暂不可用，预览可能已过期。" : "各列按对应的固定时差计算。手动指定目的地不受轮换限制。";
  replaceStable($('rotation-preview'), node("h2", "轮换预览"), table, node("p", note, "muted small"));
}

function showBlacklistError(message) {
  const feedback = $('blacklist-error'), input = $('blacklist-input');
  feedback.textContent = message;
  feedback.hidden = !message;
  if (message) input.setAttribute("aria-invalid", "true");
  else input.removeAttribute("aria-invalid");
}

function renderBlacklist() {
  const list = $('blacklist'), query = $('blacklist-search').value.toLowerCase();
  const paths = state.blacklist.filter(path => path.toLowerCase().includes(query));
  $('blacklist-count').textContent = `${query ? `${paths.length} / ` : ""}${state.blacklist.length} 条`;
  list.replaceChildren(...(paths.length ? paths.map((path, index) => {
    const item = node("li", null, "blacklist-item"), remove = node("button", "移除");
    remove.type = "button";
    remove.disabled = state.saving || state.loadingConfig || state.config.readonly;
    remove.setAttribute("aria-label", `移除 ${path}`);
    remove.onclick = () => {
      state.blacklist.splice(state.blacklist.indexOf(path), 1);
      renderBlacklist();
      markDirty();
      const next = list.querySelectorAll("button")[Math.min(index, paths.length - 2)];
      (next || $('blacklist-search')).focus();
    };
    item.append(node("code", path, "blacklist-path"), remove);
    return item;
  }) : [node("li", query ? "未找到匹配路径。" : "当前没有排除路径。", "empty")]));
}

function blacklistBatch(value) {
  const known = new Set(state.blacklist), added = [], invalid = [];
  let skipped = 0;
  for (const [index, path] of value.split("\n").entries()) {
    if (!path) continue;
    if (!path.trim() || /[\u0000-\u001f\u007f\\]/.test(path) || /^[a-z]:\//i.test(path)
        || path.split("/").some(part => ["", ".", ".."].includes(part))) invalid.push(index + 1);
    else if (known.has(path)) skipped++;
    else {
      known.add(path);
      added.push(path);
    }
    if (known.size > 900) return {issue: "最多可保存 900 条排除路径。请先减少条目。"};
  }
  if (invalid.length) return {issue: `第 ${invalid.slice(0, 10).join("、")} 行${invalid.length > 10 ? "等" : ""}路径无效。请用 / 分隔相对文件路径，不要包含绝对路径、空段、. 或 ..。`};
  if (!added.length) return {issue: skipped ? "这些路径已在排除列表中" : "请填写相对文件路径"};
  return {added, skipped, issue: ""};
}

function addBlacklistPath() {
  if ($('blacklist-add').matches(":disabled")) return;
  const input = $('blacklist-input'), {issue, added, skipped} = blacklistBatch(input.value);
  showBlacklistError(issue);
  if (!issue) {
    state.blacklist.push(...added);
    input.value = "";
    $('blacklist-search').value = "";
    renderBlacklist();
    markDirty();
    setConfigFeedback(`已添加 ${added.length} 条到草稿${skipped ? `，跳过 ${skipped} 条重复路径` : ""}。`);
  }
  input.focus();
}

function blacklistDiff(paths, previous = state.config.blacklist) {
  const saved = new Set(previous), draft = new Set(paths);
  return {added: paths.filter(path => !saved.has(path)), removed: [...saved].filter(path => !draft.has(path))};
}

function renderConfig(config, draft = config) {
  state.config = config;
  state.busy = config.busy;
  state.configStale = false;
  state.order = [...draft.settings.rotation.destinations];
  state.blacklist = [...draft.blacklist];
  $('blacklist-input').value = "";
  $('blacklist-search').value = "";
  showBlacklistError("");
  renderBlacklist();
  $('settings-fields').replaceChildren(...fieldGroups.map(({section, title, fields}) => {
    const group = node("fieldset");
    if (section === "general" && fields[0][0] === "checkers") {
      const advanced = node("details", null, "advanced-settings");
      advanced.dataset.settingsPanel = section;
      group.setAttribute("aria-label", title);
      group.append(...fields.map(field => settingField(section, draft.settings[section], field)));
      advanced.append(node("summary", title), group);
      return advanced;
    }
    group.dataset.settingsPanel = settingsPanel(section);
    group.append(node("legend", title));
    for (const field of fields) {
      group.append(settingField(section, draft.settings[section], field));
      if (field[0] === "enabled" && section !== "rotation") group.append(node("p", "未启用。下列参数会保留，启用后生效。", "disabled-note muted small"));
    }
    return group;
  }));
  destinationLimitEditor(draft);
  state.dirty = draft !== config && Object.keys(readConfigDraft(false)).length > 1;
  const policies = config.destinations.map(dest => {
    const row = node("li", null, "policy-heading");
    row.append(node("strong", dest.name), deletionPolicyTag(dest.missing_policy), deletionPolicyLink(dest, config.readonly));
    return row;
  });
  replaceStable($('policy-list'), ...(policies.length ? policies : [node("li", "尚无目的地，请先在 NAS 配置备份目的地", "empty")]));
  renderConfigRules(config);
  renderEffectiveConfig(config);
  updateSettingContext();
  $('settings-loading').hidden = $('settings-retry').hidden = true;
  applySettingsGroup();
}

async function loadConfig() {
  if (state.saving || state.loadingConfig || state.loadingReview) return;
  if (hasConfigDraft() && !confirm("重新载入会丢弃当前未保存的修改。继续吗？")) return;
  const epoch = state.authEpoch;
  const retryFocused = document.activeElement === $('settings-retry');
  state.loadingConfig = true;
  $('settings-retry').hidden = true;
  if (!state.config) {
    $('settings-form').hidden = true;
    $('settings-loading').hidden = false;
    $('settings-loading').querySelector('.spinner').hidden = false;
    $('settings-load-text').textContent = "正在读取配置…";
  }
  updateSaveState();
  try {
    const config = await requestConfig();
    if (epoch !== state.authEpoch) return;
    state.configError = false;
    state.configFeedback = "";
    renderConfig(config);
    if (retryFocused && state.route.page === "settings" && document.activeElement === document.body) {
      $('settings-nav').querySelector('[aria-current="page"]').focus();
    }
  } catch (error) {
    if (epoch !== state.authEpoch) return;
    if (state.config) setConfigFeedback(error.message, true);
    else {
      $('settings-loading').querySelector('.spinner').hidden = true;
      $('settings-load-text').textContent = error.message;
      $('settings-retry').hidden = false;
    }
  } finally {
    if (epoch === state.authEpoch) {
      state.loadingConfig = false;
      updateSaveState();
    }
  }
}

function renderConfigRules(config) {
    const roots = Object.fromEntries(config.sources.map(s => [s.name, s.root]));
    $('source-filter-section').hidden = false;
    $('source-filters').replaceChildren(...config.sources.map(source => {
      const card = node("article", null, "source-filter");
      const header = node("div", null, "source-filter-header");
      const title = node("div");
      title.append(node("strong", source.name), node("div", source.root, "source-filter-root"));
      const excluded = Array.isArray(source.exclude) ? source.exclude : [];
      const included = Array.isArray(source.include) ? source.include : [];
      header.append(title);
      const rules = node("div", null, "source-filter-rules");
      const includeGroup = node("div", null, "source-filter-group");
      includeGroup.append(node("span", "包含规则", "source-filter-label"));
      const includeList = node("div", null, "rule-list");
      if (included.length) includeList.append(...included.map(pattern => node("code", pattern)));
      else includeList.append(node("span", "全部文件（未设置 include）", "source-filter-empty"));
      includeGroup.append(includeList);
      const excludeGroup = node("div", null, "source-filter-group");
      excludeGroup.append(node("span", "实际生效的排除规则", "source-filter-label"));
      const excludeList = node("div", null, "rule-list");
      if (excluded.length) excludeList.append(...excluded.map(pattern => node("code", pattern)));
      else excludeList.append(node("span", "无排除规则", "source-filter-empty"));
      excludeGroup.append(excludeList);
      rules.append(includeGroup, excludeGroup);
      card.append(header, rules);
      return card;
    }));
    $('mapping-section').hidden = false;
    $('mappings').replaceChildren(...config.destinations.map(dest => {
      const item = node("div", null, "mapping");
      item.append(node("strong", `${dest.name}（${dest.remote}）`));
      for (const map of dest.maps) item.append(node("div", `${roots[map.source]} → ${dest.remote}:${map.remote_base}`, "mapping-line"));
      return item;
    }));
}

function renderEffectiveConfig(config) {
  const saved = new Map(config.destinations.map(dest => [dest.name, dest]));
  for (const field of state.limitFields) field.saved = saved.get(field.name)?.[field.key];
  updateLimitFields();
}
function fieldIssue(input) {
  if (!input.validity || input.disabled) return "";
  const {section, key, valueType} = input.dataset;
  const raw = input.value.trim();
  const required = input.required || (key === "start_date" && $(`${section}-enabled`).checked);
  if (input.validity.badInput) return "请填写有效的值";
  if (required && !raw) return input.closest(".limit-row") ? "请填写独立限额" : "请填写此项";
  if (key === "tpslimit" && input.valueAsNumber <= 0) return "每秒请求数必须大于 0";
  if (key === "utc_offset" && !validOffset(raw)) return "请输入固定时差，如 +08:00，最大为 ±14:00";
  if (input.unit && raw) {
    const value = limitText(input);
    if (limitUnits(key) === sizeUnits) {
      const [amount, code] = limitParts(key, value);
      if (!/^\d+(?:\.\d+)?$/.test(amount) || !Number.isFinite(Number(amount)) || Number(amount) <= 0) return "请输入正数并选择容量单位";
      const power = Object.keys(sizeUnits).indexOf(code);
      const [whole, fraction = ""] = amount.split(".");
      const scale = 10n ** BigInt(fraction.length);
      const size = BigInt(whole + fraction) * 1024n ** BigInt(power);
      if (size % scale) return "容量必须为整数个字节";
      if (size / scale > 9223372036854775807n) return "容量超过允许的最大值";
    } else if (!/^(?:\d+(?:\.\d+)?(?:ns|us|µs|ms|s|m|h|d|w))+$/.test(value) || !/[1-9]/.test(value)) {
      return "请输入正数并选择单位，或填写组合时长，如 1h30m";
    }
  }
  if (input.validity.valid) return "";
  if (input.type === "number") return `请输入${input.max ? `${input.min} 至 ${input.max} 之间` : `大于等于 ${input.min}`}的${valueType === "integer" ? "整数" : "数字"}`;
  return "请检查输入格式";
}

function showFieldError(input, message) {
  if (input === $('blacklist-input')) { showBlacklistError(message); return; }
  const field = input.closest(".field, .limit-row");
  if (!field) return;
  let error = field.querySelector(".field-error");
  if (!message && !error) return;
  if (!error) {
    error = node("small", "", "field-error");
    error.id = `${input.id || field.querySelector('[id]').id}-error`;
    error.setAttribute("aria-live", "polite");
    field.append(error);
    const descriptions = [input.getAttribute("aria-describedby"), error.id].filter(Boolean);
    input.setAttribute("aria-describedby", descriptions.join(" "));
  }
  if (error.textContent !== message) error.textContent = message;
  error.hidden = !message;
  if (message) input.setAttribute("aria-invalid", "true");
  else input.removeAttribute("aria-invalid");
}

function validateField(input, group, message) {
  showFieldError(input, message);
  setConfigFeedback("请检查标出的设置", true);
  input.closest("details")?.setAttribute("open", "");
  if (state.route.group !== group) {
    state.settingsFocus = input;
    location.hash = `#settings/${group}`;
  } else input.focus();
}

function readConfigDraft(check = true) {
  const blacklistInput = $('blacklist-input');
  if (check && blacklistInput.value !== "") {
    const message = blacklistBatch(blacklistInput.value).issue || "请先将路径添加到草稿，或清空后再检查变更";
    validateField(blacklistInput, "rules", message);
    return null;
  }
  const base = state.config.settings, settings = {}, limits = Object.create(null);
  if (!sameValue(state.order, base.rotation.destinations)) settings.rotation = {destinations: [...state.order]};
  for (const input of $('settings-fields').querySelectorAll("[data-section]")) {
    const {section, key, valueType} = input.dataset;
    const raw = input.value.trim(), number = ["integer", "number"].includes(valueType);
    const issue = check && fieldIssue(input);
    if (issue) {
      validateField(input, settingsPanel(section), issue);
      return null;
    }
    const previous = base[section][key];
    let value = valueType === "boolean" ? input.checked : number ? (Number.isFinite(input.valueAsNumber) ? input.valueAsNumber : raw) : limitText(input, previous);
    if (percentage(key) && typeof value === "number") value = value === shiftDecimal(previous, 2) ? previous : shiftDecimal(value, -2);
    if (!sameValue(value, previous)) (settings[section] ||= {})[key] = value;
  }
  const current = new Map(state.config.destinations.map(dest => [dest.name, dest]));
  for (const {name, key, mode, input} of state.limitFields) {
    const before = current.get(name)[key] ?? null;
    const raw = input.value.trim();
    const issue = check && mode.value === "override" && fieldIssue(input);
    if (issue) {validateField(input, "general", issue); return null;}
    const value = mode.value === "override" ? (raw ? limitText(input, before) : "") : null;
    if (!sameValue(value, before)) {
      if (!limits[name]) limits[name] = {};
      limits[name][key] = value;
    }
  }
  const payload = {version: state.config.version};
  if (Object.keys(settings).length) payload.settings = settings;
  if (Object.keys(limits).length) payload.destination_limits = limits;
  const {added, removed} = blacklistDiff(state.blacklist);
  if (added.length || removed.length) payload.blacklist = [...state.blacklist];
  return payload;
}

function configValue(value) {
  if (value == null || value === "") return "未设置";
  if (typeof value === "boolean") return value ? "开启" : "关闭";
  return Array.isArray(value) ? value.join(" → ") : String(value);
}

function configDiff(payload) {
  const changes = [], labels = new Map(effectiveLabels);
  for (const {section, title, fields} of fieldGroups) {
    for (const [key, label, , , choices] of fields) {
      if (!Object.hasOwn(payload.settings?.[section] || {}, key)) continue;
      const before = state.config.settings[section][key], after = payload.settings[section][key];
      if (!sameValue(before, after)) changes.push({section, key, label: `${title} / ${label}`, before, after, choices});
    }
  }
  const previous = new Map(state.config.destinations.map(dest => [dest.name, dest]));
  for (const [name, overrides] of Object.entries(payload.destination_limits || {})) {
    for (const [key, after] of Object.entries(overrides)) {
      const before = previous.get(name)?.[key] ?? null;
      if (!sameValue(before, after)) changes.push({section: "destination", name, key, label: `${name} / ${labels.get(key)}`, before, after});
    }
  }
  if (payload.blacklist) {
    const {added, removed} = blacklistDiff(payload.blacklist);
    for (const [paths, after] of [[added, true], [removed, false]]) {
      for (const key of paths) changes.push({section: "blacklist", key, label: `上传排除路径 / ${key}`, before: !after, after});
    }
  }
  return changes;
}

function displayChange(change, value, general) {
  if (change.section === "destination") return value === undefined ? "目的地已移除" : value === null ? `继承 ${formattedLimit(change.key, general[change.key])}` : `独立 ${formattedLimit(change.key, value)}`;
  if (change.section === "blacklist") return value ? "在排除列表中" : "不在排除列表";
  if (limitUnits(change.key)) return formattedLimit(change.key, value);
  if (percentage(change.key)) return `${shiftDecimal(value, 2)}%`;
  return change.choices?.[value] ?? configValue(value);
}

function showReview(payload, rollback = false) {
  const changes = configDiff(payload);
  if (!changes.length) {
    state.dirty = false;
    setConfigFeedback("没有需要保存的变更。");
    return;
  }
  const blacklistOnly = changes.every(change => change.section === "blacklist");
  state.review = {changes, rollback, payload: rollback ? {version: payload.version, backup_version: payload.backup_version} : payload};
  const list = node("dl", null, "review-list");
  const general = state.config.settings.general, nextGeneral = {...general, ...payload.settings?.general};
  for (const change of changes) {
    const row = node("div", null, "review-row"), values = node("dd", null, "review-values");
    values.append(node("span", `当前：${displayChange(change, change.before, general)}`, "muted"), node("strong", `变更为：${displayChange(change, change.after, nextGeneral)}`));
    row.append(node("dt", change.label), values);
    if (change.section === "general" && effectiveLabels.some(([key]) => key === change.key)) {
      const inherited = [], independent = [];
      for (const dest of state.config.destinations) {
        const next = {...dest, ...payload.destination_limits?.[dest.name]};
        (next[change.key] == null ? inherited : independent).push(dest.name);
      }
      const scope = [`继承全局：${inherited.join("、") || "无"}`];
      if (independent.length) scope.push(`独立设置：${independent.join("、")}`);
      if (["max_transfer", "max_duration"].includes(change.key)) scope.push("所有目的地仍受全局总量限制");
      values.append(node("small", scope.join(" · "), "muted"));
    }
    list.append(row);
  }
  $('config-review-title').textContent = rollback ? "确认恢复上一版本" : "确认配置变更";
  $('config-review-note').textContent = rollback
    ? "只恢复常用设置，下一次任务生效。不会恢复排除路径、删除策略、已删除的文件或账本。"
    : blacklistOnly ? "下一次备份任务会读取新的上传排除路径。保存不会立即修改远端文件或账本。"
    : "保存后，下一次备份任务读取新配置；已设的独立限额不会随全局默认值变更。";
  const notes = [];
  if (changes.some(change => change.section === "blacklist" && !change.after)) notes.push(node("p", blacklistRemovalWarning, "notice"));
  if (changes.some(change => change.section === "general" && change.key === "log_keep" && change.after < change.before)) {
    notes.push(node("p", "下次任务创建运行日志时会清理超出保留数量的旧日志。调回保留数无法找回已清理的日志。", "notice"));
  }
  $('config-review-body').replaceChildren(...notes, list);
  $('config-review-status').textContent = "";
  $('confirm-config-review').textContent = rollback ? "恢复配置" : "保存配置";
  $('config-review').showModal();
  $('cancel-config-review').focus();
  updateSaveState();
  if (state.configStale && !rollback) saveReview();
}

async function prepareRollback() {
  if ($('rollback-config').disabled) return;
  const epoch = state.authEpoch;
  state.loadingReview = true;
  updateSaveState();
  try {
    const payload = await api('/api/config/rollback');
    if (epoch !== state.authEpoch || state.route.page !== "settings" || hasConfigDraft()) return;
    if (payload.version !== state.config.version) setConfigFeedback("配置已更新，请重新载入后再恢复。", true);
    else showReview(payload, true);
  } catch (error) {
    if (epoch === state.authEpoch) setConfigFeedback(error.message, true);
  } finally {
    if (epoch === state.authEpoch) {
      state.loadingReview = false;
      updateSaveState();
    }
  }
}

function currentValue(config, change) {
  if (change.section === "blacklist") return config.blacklist.includes(change.key);
  if (change.section === "destination") {
    const dest = config.destinations.find(item => item.name === change.name);
    return dest ? dest[change.key] ?? null : undefined;
  }
  return config.settings[change.section][change.key];
}

function applyMergedDraft(config, changes) {
  const draft = JSON.parse(JSON.stringify(config));
  for (const {section, name, key, after} of changes) {
    if (section === "blacklist") {
      if (after) draft.blacklist.push(key);
      else draft.blacklist = draft.blacklist.filter(path => path !== key);
    } else if (section === "destination") {
      const dest = draft.destinations.find(item => item.name === name);
      if (after === null) delete dest[key];
      else dest[key] = after;
    } else draft.settings[section][key] = after;
  }
  renderConfig(config, draft);
  setConfigFeedback(state.dirty ? "已保留草稿并载入其他更新。请再次检查变更后保存。" : "已采用服务器上的设置。");
}

function reconcileReview(review, latest) {
  state.configStale = true;
  state.busy = latest.busy;
  const pending = review.changes.filter(change => !sameValue(currentValue(latest, change), change.after));
  if (!pending.length) {
    renderConfig(latest);
    setConfigFeedback("已核实，服务器上的设置与本次确认的变更一致。");
    return;
  }
  if (review.rollback) {
    renderConfig(latest);
    setConfigFeedback("已读取当前配置。请重新预览上一版本后再恢复。", true);
    return;
  }
  if (latest.version === review.payload.version) {
    state.configStale = false;
    setConfigFeedback("服务器上仍是原版本。草稿已保留，可以再次检查并保存。", true);
    return;
  }
  const keep = [], choices = [], list = node("div", null, "review-list");
  for (const change of pending) {
    const current = currentValue(latest, change);
    if (sameValue(current, change.before)) {keep.push(change); continue;}
    const row = node("div", null, "review-row"), select = node("select"), label = node("label", change.label);
    select.id = `conflict-choice-${choices.length}`;
    label.htmlFor = select.id;
    const orderChanged = change.section === "rotation" && change.key === "destinations"
      && !sameValue([...current].sort(), [...change.after].sort());
    select.append(new Option("请选择要保留的值", ""), new Option(`采用服务器值 · ${displayChange(change, current, latest.settings.general)}`, "server"));
    const mine = new Option(`保留我的修改 · ${displayChange(change, change.after, {...latest.settings.general, ...review.payload.settings?.general})}`, "mine");
    mine.disabled = current === undefined || orderChanged;
    select.append(mine);
    select.onchange = updateSaveState;
    row.append(label, select);
    if (mine.disabled) row.append(node("small", "目的地名单已变化，请采用服务器值后重新调整。", "muted"));
    list.append(row);
    choices.push({select, change});
  }
  if (!choices.length) {applyMergedDraft(latest, keep); return;}
  state.review = {merge: true, latest, keep, choices};
  $('config-review-title').textContent = "选择要保留的设置";
  $('config-review-note').textContent = "以下设置也在其他位置被修改。其余草稿会自动保留，应用选择后可再次检查并保存。";
  $('config-review-body').replaceChildren(list);
  $('config-review-status').textContent = "";
  $('confirm-config-review').textContent = "应用选择";
  choices[0].select.focus();
}

function focusConfigError(error) {
  if (error.field === "general.blacklist") {
    validateField($('blacklist-input'), "rules", error.message);
    return;
  }
  const limit = state.limitFields.find(field => `destination.${field.name}.${field.key}` === error.field);
  const input = limit?.input || $(error.field.replace(".", "-"));
  if (input) validateField(input.querySelector('button:not(:disabled)') || input, limit ? "general" : settingsPanel(error.field.split(".")[0]), error.message);
}

async function saveReview() {
  if ($('confirm-config-review').disabled || !state.review) return;
  const review = state.review, epoch = state.authEpoch;
  if (review.merge) {
    const mine = review.choices.filter(choice => choice.select.value === "mine").map(choice => choice.change);
    applyMergedDraft(review.latest, [...review.keep, ...mine]);
    $('config-review').close();
    $('settings-state').focus();
    return;
  }
  let fieldError;
  state.saving = true;
  updateSaveState();
  try {
    if (!state.configStale) {
      $('config-review-status').textContent = "正在保存配置…";
      try {
        const config = await requestConfig(review.rollback ? '/api/config/rollback' : '/api/config', review.payload);
        if (epoch !== state.authEpoch) return;
        if (review.changes.some(change => !sameValue(currentValue(config, change), change.after))) {
          throw new ApiError("保存结果需要重新核实。", 200, "INVALID_RESPONSE");
        }
        renderConfig(config);
        setConfigFeedback(review.rollback ? "已恢复上一版本的设置，下一次任务生效。" : "已保存，下一次任务生效。");
        refresh();
        return;
      } catch (error) {
        if (epoch !== state.authEpoch) return;
        if (!(error instanceof ApiError) || error.code === "INCOMPLETE_PUBLISH"
            || (error.status && error.status < 500 && error.code !== "INVALID_RESPONSE" && error.code !== "VERSION_CONFLICT")) throw error;
      }
    }
    state.configStale = true;
    $('config-review-status').textContent = "正在读取服务器配置，核实变更…";
    const latest = await requestConfig();
    if (epoch === state.authEpoch) reconcileReview(review, latest);
  } catch (error) {
    if (epoch !== state.authEpoch) return;
    if (error.code === "TASK_BUSY") {state.busy = true; setConfigFeedback("");}
    else {
      if (error.field) fieldError = error;
      setConfigFeedback(state.configStale ? `暂时无法核实配置。${error.message} 请恢复连接后重新核对。` : error.message, true);
    }
  } finally {
    if (epoch === state.authEpoch) {
      state.saving = false;
      updateSaveState();
      if (state.review === review) {
        $('config-review').close();
        if (fieldError) focusConfigError(fieldError);
        else $('settings-state').focus();
      }
    }
  }
}

function readRoute() {
  const [path, query] = location.hash.slice(1).split("?"), [section, detail, extra] = path.split("/");
  const params = new URLSearchParams(query);
  if (extra !== undefined) return {page: "overview"};
  try {
    if (section === "runs" && detail) {
      const page = Number(params.get("event_page"));
      const kind = params.get("event_kind");
      return {page: "run", id: decodeURIComponent(detail), eventPage: Number.isSafeInteger(page) && page > 0 ? page : 1,
        eventKind: ["ok", "deleted", "error"].includes(kind) ? kind : "all", eventPath: (params.get("event_path") || "").slice(0, 512)};
    }
    if (section === "destinations") return {page: section, name: detail ? decodeURIComponent(detail) : null,
      openPolicy: !!detail && params.get("panel") === "deletion-policy"};
  } catch (_) {return {page: "overview"};}
  if (section === "settings") return {page: section, group: Object.prototype.hasOwnProperty.call(settingsGroups, detail) ? detail : "general"};
  if (section === "history" && !detail) return {page: section, params};
  return {page: "overview"};
}

function setPageTitle(text) {
  $('page-title').textContent = text;
  document.title = `${text} · sync-scanner`;
}

function restoreOpener(origin) {
  const container = origin && $(origin.container);
  const opener = container && [...container.querySelectorAll('[data-focus-key]')].find(link => link.dataset.focusKey === origin.key);
  if (!opener) return false;
  opener.focus({preventScroll: true});
  window.scrollBy(0, opener.getBoundingClientRect().top - Math.min(origin.top, window.innerHeight - opener.offsetHeight));
  return true;
}

function applyRoute(moveFocus = true) {
  if (!state.authenticated) return;
  const route = readRoute(), previous = state.route;
  const clicked = state.linkOrigin;
  state.linkOrigin = null;
  const {page} = route;
  state.route = route;
  updatePolicyControls();
  const inRun = page === "run";
  const sameRun = inRun && previous.page === "run" && previous.id === route.id;
  if (!inRun) {state.runRequest++; state.runView = null;}
  for (const [name, id] of Object.entries(panels)) $(id).hidden = name !== page;
  for (const link of document.querySelectorAll('[data-tab]')) {
    const active = link.dataset.tab === (inRun ? "history" : page);
    link.classList.toggle("active", active);
    if (active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  const titles = {overview: "备份总览", destinations: route.name || "目的地", history: "运行记录", run: "运行详情", settings: "设置"};
  if (!sameRun) {
    setPageTitle(titles[page]);
    $('page-subtitle').textContent = page === "history" ? "显示已保留的最近 50 次运行"
      : page === "settings" ? "配置在下一次备份时生效。执行时间由 NAS 计划任务管理。" : "";
  }
  $('updated').hidden = page !== "overview";
  $('refresh-controls').hidden = page === "settings";
  const back = $('back-link');
  back.hidden = !(inRun || (page === "destinations" && route.name));
  if (!back.hidden) {
    const fromOverview = previous.page === "overview";
    const fallback = fromOverview ? "#overview" : inRun ? historyHref(state.filters) : "#destinations";
    const returning = previous.origin?.page === location.hash;
    route.origin = history.state?.origin || (sameRun && previous.origin) || (returning ? previous.origin.parent : clicked?.target === location.hash ? clicked : null);
    route.returnTo = route.origin?.page || history.state?.returnTo || (sameRun && previous.returnTo) || fallback;
    history.replaceState({...history.state, origin: route.origin, returnTo: route.returnTo}, "");
    back.href = route.returnTo;
    back.lastElementChild.textContent = route.returnTo === "#overview" ? "返回总览" : route.returnTo === "#settings/deletion" ? "返回删除策略"
      : route.returnTo.startsWith("#runs/") ? "返回运行详情" : route.returnTo.startsWith("#destinations/") ? "返回目的地详情"
      : route.returnTo === "#destinations" ? "返回目的地列表" : "返回运行记录";
  }
  if (page === "destinations") renderDestinationPage();
  if (page === "history") {
    state.filters = {destination: route.params.get("destination") || "all", command: route.params.get("command") || "all",
      result: route.params.get("result") || "all"};
    if (![...$('history-filter').options].some(option => option.value === state.filters.result)) state.filters.result = "all";
    renderHistory();
  }
  if (inRun) {
    loadRun(route.id, route.eventPage);
  }
  if (page === "settings") {
    applySettingsGroup();
    if (!state.config || (state.configStale && !hasConfigDraft() && !state.review)) loadConfig();
  }
  if (state.settingsFocus && page === "settings") {
    state.settingsFocus.focus();
    state.settingsFocus = null;
  } else if (moveFocus && !sameRun && !$('deletion-policy-dialog').open && !(page === "settings" && previous.page === "settings" && document.activeElement.closest('#settings-nav'))) {
    let previousKey;
    if (previous.page === "run" && ["history", "overview"].includes(page)) previousKey = `run:${previous.id}`;
    if (previous.name && (page === "overview" || (page === "destinations" && !route.name))) previousKey = destinationHref(previous.name);
    const origin = previous.origin?.page === (location.hash || "#overview") ? previous.origin : null;
    const entry = previousKey && [...$(panels[page]).querySelectorAll("[data-focus-key]")].find(link => link.dataset.focusKey === previousKey);
    if (origin && inRun) route.restore = origin;
    else if (restoreOpener(origin)) return;
    else if (entry) entry.focus();
    else {
      window.scrollTo(0, 0);
      $('page-title').focus({preventScroll: true});
    }
  }
}

function setServiceStatus(text, status = "") {
  const label = $('service-label');
  if (label.textContent !== text) label.textContent = text;
  label.parentElement.dataset.status = status;
}

function activate(moveFocus = true) {
  state.authEpoch++;
  state.authenticated = true;
  $('boot').hidden = $('login').hidden = true;
  $('app').hidden = false;
  $('token').value = "";
  setTokenVisibility(false);
  notice("");
  setServiceStatus("正在读取状态");
  $('ledger-time').textContent = "";
  $('updated').textContent = "尚未读取状态";
  $('today-destination').textContent = "正在读取…";
  $('today-note').textContent = "";
  for (const id of ["health-alerts", "ledger-summary", "history-trend"]) $(id).replaceChildren();
  $('rotation').replaceChildren();
  $('rotation-note').textContent = "";
  $('activity').className = "activity";
  $('activity-status').textContent = "正在读取任务状态…";
  $('activity-body').replaceChildren();
  showDestinationPlaceholder("正在读取目的地状态…");
  renderRuns($('recent-runs'), []);
  $('settings-form').hidden = true;
  $('settings-state').tabIndex = -1;
  applyRoute(moveFocus);
  refresh();
}

function setTokenVisibility(visible) {
  $('token').type = visible ? "text" : "password";
  $('toggle-token').textContent = visible ? "隐藏口令" : "显示口令";
}

async function checkSession(moveFocus = false) {
  $('boot-retry').hidden = true;
  $('boot-message').textContent = "正在连接控制台…";
  try {
    const session = await api('/api/session');
    if (session.authenticated !== true) throw new ApiError("无法确认会话，请重新连接。");
    activate(moveFocus);
  }
  catch (error) {
    if (error.status === 401) signedOut();
    else {
      $('boot-message').textContent = error.message;
      $('boot-retry').hidden = false;
    }
  }
}

$('settings-form').noValidate = true;
$('settings-form').addEventListener('focusout', event => {
  const input = event.target;
  if (input.matches('.field input, .limit-row input')) {
    const issue = fieldIssue(input);
    if (issue) showFieldError(input, issue);
  }
  if (input === $('blacklist-input') && input.value) showBlacklistError(blacklistBatch(input.value).issue);
});
$('settings-form').addEventListener('submit', event => {
  event.preventDefault();
  if ($('save-config').disabled) return;
  const payload = readConfigDraft();
  if (payload) showReview(payload);
});
$('login-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = $('login-form').querySelector('[type="submit"]');
  if (button.disabled) return;
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  button.textContent = "正在登录…";
  $('login-error').textContent = "";
  $('token').removeAttribute("aria-invalid");
  try {await api('/api/login', {token: $('token').value}); activate();}
  catch (error) {
    $('login-error').textContent = error.message;
    if (error.status === 401) $('token').setAttribute("aria-invalid", "true");
    $('token').focus();
  } finally {button.disabled = false; button.setAttribute("aria-busy", "false"); button.textContent = "登录";}
});
$('token').addEventListener('input', () => {
  $('token').removeAttribute("aria-invalid");
  $('login-error').textContent = "";
});
$('toggle-token').onclick = () => setTokenVisibility($('token').type === "password");
$('boot-retry').onclick = () => checkSession(true);
$('logout').onclick = async () => {
  if (hasConfigDraft() && !confirm("退出会丢弃未保存的修改。继续吗？")) return;
  $('logout').disabled = true;
  try {await api('/api/logout', {}); signedOut();}
  catch (error) {if (state.authenticated) notice(error.message);}
  finally {$('logout').disabled = false;}
};
$('refresh').onclick = () => refresh(true);
try {restoreRefreshInterval(localStorage.getItem(refreshStorageKey));} catch (_) {}
refreshControl.onchange = () => {
  schedule();
  try {localStorage.setItem(refreshStorageKey, refreshControl.value);} catch (_) {}
};
window.addEventListener('storage', event => {
  if (event.key === refreshStorageKey || event.key === null) restoreRefreshInterval(event.newValue);
});
document.addEventListener('visibilitychange', () => {
  clearTimeout(state.timer);
  if (!document.hidden && state.authenticated && refreshControl.value !== "off") refresh();
});
document.querySelector('.skip-link').onclick = event => {event.preventDefault(); $('main-content').focus();};
$('app').addEventListener('click', event => {
  if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
  const link = event.target.closest('a[data-focus-key]');
  if (!link || !/^#(?:runs|destinations)\//.test(link.hash)) return;
  state.linkOrigin = {target: link.hash, page: location.hash || "#overview", container: link.closest('[id]').id,
    key: link.dataset.focusKey, top: link.getBoundingClientRect().top, parent: state.route.origin};
});
for (const [key, id] of [["result", "history-filter"], ["destination", "history-destination"], ["command", "history-command"]]) {
  $(id).onchange = () => {
    state.filters[key] = $(id).value;
    history.replaceState(null, "", historyHref(state.filters));
    renderHistory();
  };
}
$('reload-config').onclick = $('settings-retry').onclick = loadConfig;
$('blacklist-add').onclick = addBlacklistPath;
$('blacklist-search').oninput = renderBlacklist;
$('blacklist-search').onkeydown = event => {if (event.key === "Enter") event.preventDefault();};
$('blacklist-input').addEventListener("input", event => {
  const input = event.target;
  if (input.hasAttribute("aria-invalid")) showBlacklistError(input.value ? blacklistBatch(input.value).issue : "");
  setConfigFeedback("");
});
$('blacklist-input').addEventListener("keydown", event => {
  if (event.key === "Enter" && (event.ctrlKey || event.metaKey) && !event.isComposing) {event.preventDefault(); addBlacklistPath();}
});
$('policy-keep').onchange = $('policy-delete').onchange = event => {
  if (!state.policyEditor || !event.target.checked) return;
  state.policyEditor.selection = event.target.value;
  $('policy-confirmation').value = "";
  updatePolicyControls();
};
$('policy-confirmation').oninput = updatePolicyControls;
$('policy-confirmation').onblur = event => {
  const input = event.target;
  if (state.policyEditor && input.value && input.value !== state.policyEditor.destination) {
    input.setAttribute("aria-invalid", "true");
    $('policy-confirm-error').hidden = false;
  }
};
$('policy-reload').onclick = loadDeletionPolicy;
$('policy-cancel').onclick = () => $('deletion-policy-dialog').close();
$('deletion-policy-form').onsubmit = saveDeletionPolicy;
$('deletion-policy-dialog').addEventListener("cancel", event => {if (state.policyEditor?.saving) event.preventDefault();});
$('deletion-policy-dialog').addEventListener("close", () => {
  if ($('deletion-policy-dialog').open) return;
  const editor = state.policyEditor;
  state.policyEditor = null;
  $('policy-confirmation').value = "";
  if (!state.authenticated || !editor) return;
  const opener = viewingDestination(editor.destination) ? $('destination-content').querySelector('[aria-controls="deletion-policy-dialog"]') : null;
  (opener || $('page-title')).focus();
  updateSaveState();
});
$('rollback-config').onclick = prepareRollback;
function dismissConfigReview() {
  const opener = $(state.review?.rollback ? "rollback-config" : "save-config");
  $('config-review').close();
  (opener.disabled ? $('settings-state') : opener).focus({preventScroll: true});
}
$('cancel-config-review').onclick = dismissConfigReview;
$('confirm-config-review').onclick = saveReview;
$('config-review').addEventListener('close', () => {if (!$('config-review').open) state.review = null;});
$('config-review').addEventListener('cancel', event => {
  event.preventDefault();
  if (!state.saving) dismissConfigReview();
});
window.addEventListener('beforeunload', event => {if (hasConfigDraft()) {event.preventDefault(); event.returnValue = "";}});
window.addEventListener('hashchange', () => applyRoute());
checkSession();
