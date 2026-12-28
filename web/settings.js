"use strict";

const byId = id => document.getElementById(id);
const pages = {general:"通用", sources:"数据源", pricing:"计价"};
const states = {ok:"采集中", partial:"部分可用", missing:"未检测到", paused:"已暂停", starting:"正在读取", error:"采集异常"};
const tiers = {standard:"标准", default:"标准", fast:"快速", priority:"快速", ultrafast:"极速", flex:"Flex", batch:"Batch API"};
const digits = new Intl.NumberFormat("zh-CN", {maximumFractionDigits:10});
const native = window.webkit?.messageHandlers?.antidex;
let prefs, catalog, page = "general", dashboardRequest = 0;
let loadingCatalog = false, rateEdited = false, thresholdEdited = false;
let catalogRequest = 0, priceToken = null;
let saveQueue = Promise.resolve();
let loginStatus = "loading", loginPending = false, permissionPending = false;
let feedbackTimer, refreshTimer, loginTimer, alertTimer;

function item(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}

function sendNative(action, extra = {}) {
  if (!native) return false;
  try { native.postMessage({action, ...extra}); return true; }
  catch { return false; }
}

async function request(path, options) {
  const response = await fetch(path, {cache:"no-store", ...options});
  const data = await response.json();
  if (!response.ok) throw Error(typeof data.error === "string" ? data.error : "本机服务暂时无法响应");
  return data;
}

function showError(message = "", retry = false) {
  byId("problem-text").textContent = message;
  byId("retry").hidden = !retry;
  byId("problem").hidden = !message;
}

function feedback(message) {
  clearTimeout(feedbackTimer);
  byId("feedback").textContent = message;
  if (message) feedbackTimer = setTimeout(() => { byId("feedback").textContent = ""; }, 2600);
}

function pane() {
  Dropdown.dismiss();
  const key = location.hash.slice(1);
  page = Object.hasOwn(pages, key) ? key : "general";
  for (const name of Object.keys(pages)) {
    byId(name + "-pane").hidden = name !== page;
    const link = document.querySelector('nav a[href="#' + name + '"]');
    if (name === page) link.setAttribute("aria-current","page");
    else link.removeAttribute("aria-current");
  }
  byId("title").textContent = pages[page];
  if (prefs && page !== "general") readDashboard();
  if (page === "pricing") readCatalog(!!catalog);
  scheduleRefresh();
}

function renderNative() {
  if (!loginPending) byId("login").checked = loginStatus === "enabled";
  byId("login").disabled = !native || loginPending || ["loading","unavailable","requiresApproval"].includes(loginStatus);
  byId("login-approval").hidden = !native || !["unavailable","requiresApproval","notFound"].includes(loginStatus);
  byId("approve-login").disabled = loginPending;
  const loginNotes = {
    loading:"正在读取系统登录项…", unavailable:"暂时无法读取系统登录项。",
    notFound:"系统尚未识别此登录项，可尝试开启或在系统设置中添加 Antidex。",
    requiresApproval:"请在系统设置中允许此登录项。"
  };
  const loginText = native ? loginNotes[loginStatus] || "" : "在菜单栏应用中设置登录项。";
  byId("login-note").textContent = loginText;
  byId("open-folder").disabled = !native;
  byId("folder-note").textContent = native ? "计量记录保存在本机。" : "可从菜单栏应用打开本机数据目录。";
  byId("quota_alerts").disabled = permissionPending || (!native && !prefs?.quota_alerts);
  byId("alerts-note").textContent = permissionPending ? "等待系统通知授权…" : !native
    ? "可从菜单栏应用启用系统通知。" : "额度降至阈值时，在 macOS 通知中心提醒。";
}

const menuDisplay = new Dropdown(byId("menu_display"), [
  ["icon", "仅图标"], ["tokens", "今日 Token 用量"], ["cost", "今日 API 等价金额"],
  ["quota", "Codex 剩余额度（自动）"], ["quota_pair", "双额度并排"],
  ["quota_pin", "固定一个额度窗口"], ["quota_lowest", "关注窗口中剩余最低的额度"]
]);
const refreshInterval = new Dropdown(byId("refresh_seconds"), [
  [5, "5 秒"], [10, "10 秒"], [15, "15 秒"], [30, "30 秒"], [60, "1 分钟"], [300, "5 分钟"]
]);
const quotaWindows = new Map();
function setupQuotaWindows() {
  const choices = [];
  const favorites = byId("quota-favorites"), limits = byId("threshold-grid");
  for (const grid of [favorites, limits]) {
    grid.append(item("span", "模型组"), item("span", "周额度"), item("span", "5 小时"));
  }
  for (const [group, name, initial] of [["codex", "Codex", "C"], ["gemini", "Gemini", "G"],
    ["third", "Claude/GPT", "CG"], ["all", "AG 共享", "A"]]) {
    favorites.append(item("span", name));
    limits.append(item("span", name));
    for (const [period, duration, short] of [["week", "周", "周"], ["5h", "5 小时", "5h"]]) {
      const key = group + "_" + period, label = name + " · " + duration;
      choices.push([key, label]);
      const favorite = document.createElement("input");
      favorite.type = "checkbox";
      favorite.setAttribute("aria-label", "关注 " + label);
      const limit = document.createElement("input");
      Object.assign(limit, {type:"number", min:"1", max:"99", step:"1", inputMode:"numeric"});
      limit.setAttribute("aria-label", label + "额度阈值（%）");
      favorites.append(favorite);
      limits.append(limit);
      quotaWindows.set(key, {initial, short, favorite, limit});
    }
  }
  return ["menu_quota_pin", "quota-left", "quota-right"].map(id => new Dropdown(byId(id), choices));
}

function renderQuotaWindows() {
  byId("quota-pin-row").hidden = prefs.menu_display !== "quota_pin";
  byId("quota-pair-row").hidden = prefs.menu_display !== "quota_pair";
  byId("quota-favorites-row").hidden = prefs.menu_display !== "quota_lowest";
  quotaPin.set(prefs.menu_quota_pin);
  quotaLeft.set(prefs.menu_quota_pair[0]);
  quotaRight.set(prefs.menu_quota_pair[1]);
  const pair = prefs.menu_quota_pair.map(key => quotaWindows.get(key));
  const mixed = pair[0].short !== pair[1].short;
  byId("quota-example").textContent = "示例 " + pair.map(({initial, short}, i) =>
    initial + (mixed ? short : "") + (i ? " 30%" : " 93%")).join(" ");
  for (const [key, {favorite, limit}] of quotaWindows) {
    favorite.checked = prefs.menu_quota_favorites.includes(key);
    favorite.setAttribute("aria-disabled", String(favorite.checked && prefs.menu_quota_favorites.length === 1));
    if (!thresholdEdited) {
      limit.placeholder = prefs.quota_threshold;
      limit.value = prefs.quota_thresholds[key] ?? "";
    }
  }
  const count = Object.keys(prefs.quota_thresholds).length;
  byId("threshold-summary").textContent = "默认 " + prefs.quota_threshold + "%" + (count ? " · 已单独设置 " + count + " 项" : "");
  byId("recovery-row").hidden = !prefs.quota_alerts;
  byId("quota_recovery").checked = prefs.quota_recovery;
}

function render() {
  if (!prefs) return;
  document.documentElement.dataset.theme = prefs.theme;
  for (const radio of document.querySelectorAll('.segment input')) radio.checked = prefs[radio.name] === radio.value;
  menuDisplay.set(prefs.menu_display);
  refreshInterval.set(prefs.refresh_seconds);
  for (const key of ["codex_enabled","antigravity_enabled","quota_alerts","remember_panel_position"]) byId(key).checked = !!prefs[key];
  if (!rateEdited) byId("usd_cny").value = prefs.usd_cny;
  if (!thresholdEdited) byId("quota_threshold").value = prefs.quota_threshold;
  renderQuotaWindows();
  byId("reset-rate").disabled = !Number.isFinite(catalog?.default_usd_cny);
  renderRateReference();
  renderNative();
}

async function loadPreferences() {
  showError();
  try {
    prefs = await request("/api/settings");
    render();
    byId("preferences").disabled = false;
    pane();
  } catch {
    showError("无法读取偏好设置。请确认本机采集服务正在运行。", true);
  }
}

function save(changes, refreshRate = false) {
  // A native permission result can arrive while a separate change is saving.
  saveQueue = saveQueue.then(() => persist(changes, refreshRate));
  return saveQueue;
}

async function persist(changes, refreshRate) {
  if (!prefs) return;
  const focused = document.activeElement;
  Dropdown.dismiss();
  byId("preferences").disabled = true;
  showError();
  feedback(refreshRate ? "正在查询汇率…" : "保存中…");
  try {
    const data = await request(refreshRate ? "/api/exchange-rate" : "/api/settings", {
      method:"POST", headers:{"Content-Type":"application/json","X-Antidex-Request":"1"},
      body:JSON.stringify(changes)
    });
    prefs = data.settings;
    if (refreshRate || Object.hasOwn(changes,"usd_cny")) rateEdited = false;
    if (Object.hasOwn(changes,"quota_threshold")) thresholdEdited = false;
    feedback(refreshRate ? "汇率已更新" : "已保存");
    sendNative("refreshMenu", {settings:prefs});
    if (page !== "general") readDashboard();
    scheduleRefresh();
  } catch (error) {
    feedback("");
    showError((refreshRate ? "汇率未更新。" : "设置未保存。") + error.message);
  } finally {
    byId("preferences").disabled = false;
    render();
    if (focused?.matches(".dropdown") && document.activeElement === document.body) focused.focus({preventScroll:true});
  }
}

async function readDashboard() {
  if (document.hidden || page === "general") return;
  const ticket = ++dashboardRequest;
  const pricingPage = page === "pricing";
  try {
    const data = await request(pricingPage ? "/api/monitor?period=week" : "/api/quotas");
    if (ticket !== dashboardRequest) return;
    if (pricingPage) {
      const known = data.cycles.filter(cycle => cycle.start != null).length;
      const coverage = byId("coverage");
      if (!known) coverage.textContent = "等待周重置日期";
      else {
        const counts = digits.format(data.summary.priced_calls) + " / " + digits.format(data.summary.calls) + " 次";
        coverage.textContent = counts + (known < data.cycles.length ? "（已识别周期）" : "");
      }
      return;
    }
    for (const key of ["codex","antigravity"]) {
      const source = data.sources?.[key];
      const badge = byId(key + "-state");
      badge.dataset.state = source?.state || "";
      badge.textContent = states[source?.state] || "未知";
      byId(key + "-detail").textContent = source?.detail || "暂无采集状态。";
    }
  } catch {
    if (ticket !== dashboardRequest) return;
    if (pricingPage) {
      byId("coverage").textContent = "暂时无法读取";
      return;
    }
    for (const key of ["codex","antigravity"]) {
      byId(key + "-state").textContent = "暂时离线";
      byId(key + "-state").dataset.state = "error";
      byId(key + "-detail").textContent = "无法读取本机服务的采集状态。";
    }
  }
}

function scheduleRefresh() {
  clearTimeout(refreshTimer);
  if (!prefs || document.hidden || page === "general") return;
  refreshTimer = setTimeout(async () => {
    await readDashboard();
    scheduleRefresh();
  }, Math.max(prefs.refresh_seconds,10) * 1000);
}

function sourceLink(label, url) {
  try {
    if (new URL(url).protocol !== "https:") return item("span",label);
    const link = item("a",label);
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
  } catch { return item("span",label); }
}

function renderRateReference() {
  const published = prefs?.usd_cny_date;
  if (!published && !catalog) return;
  const value = published ? prefs.usd_cny : catalog.default_usd_cny;
  byId("fx-reference").replaceChildren(
    sourceLink(published ? "欧洲央行参考汇率" : "内置参考汇率", catalog?.fx_source),
    document.createTextNode(" · " + (published || catalog.fx_date) + " · " + digits.format(value) + " 元")
  );
}

function rateName(rate) {
  const name = document.createElement("td");
  name.append(sourceLink(rate.model,rate.source), item("small", [tiers[rate.tier] || rate.tier,rate.context].filter(Boolean).join(" · ")));
  return name;
}

function priceText(value) {
  return Number.isFinite(value) ? digits.format(value) : "—";
}

function renderRates() {
  if (!catalog || !byId("catalog").open) return;
  const search = byId("model-filter").value.trim().toLowerCase();
  const rows = [];
  for (const rate of catalog.rates) {
    if (!rate.model.toLowerCase().includes(search)) continue;
    const row = document.createElement("tr");
    const name = rateName(rate);
    if (Number.isFinite(rate.write_30m) && Number.isFinite(rate.write_12h)) {
      name.append(item("small", `缓存写入 30 分钟 $${digits.format(rate.write_30m)} · 12 小时 $${digits.format(rate.write_12h)}`));
    }
    row.append(name, ...[rate.input,rate.cached,rate.output].map(v => item("td",priceText(v))));
    rows.push(row);
  }
  byId("rate-rows").replaceChildren(...rows);
  byId("no-models").hidden = !!rows.length;
}

function renderUnpriced() {
  const missing = catalog?.unpriced;
  if (!missing || !byId("unpriced").open) return;
  const search = byId("unpriced-filter").value.trim().toLowerCase();
  const rows = [];
  for (const group of missing.groups) {
    const source = group.provider === "codex" ? "Codex" : "Antigravity";
    const model = group.model || "模型未记录";
    const tier = group.tier && group.tier !== "unknown" ? tiers[group.tier] || group.tier :
      group.provider === "codex" ? "档位未记录" : "";
    const reason = group.reason || "缺少计价信息";
    if (![source,model,tier,group.tier,reason].join(" ").toLowerCase().includes(search)) continue;
    const row = document.createElement("tr");
    const name = item("td",model);
    name.append(item("small",[source,tier].filter(Boolean).join(" · ")), item("small",reason));
    row.append(name, item("td",digits.format(group.calls)), item("td",priceText(group.tokens)));
    rows.push(row);
  }
  byId("unpriced-rows").replaceChildren(...rows);
  byId("unpriced-table").hidden = !rows.length;
  byId("unpriced-note").textContent = rows.length ? "" : missing.calls ? "没有匹配的记录。" : "目前没有未估价的调用。";
}

async function readCatalog(force = false) {
  if (!force && (catalog || loadingCatalog)) return;
  const ticket = ++catalogRequest;
  loadingCatalog = true;
  try {
    const data = await request("/api/pricing");
    if (ticket !== catalogRequest) return;
    catalog = data;
    renderRateReference();
    byId("reset-rate").disabled = false;
    byId("catalog-date").textContent = catalog.applied_on ? "上次更新 " + catalog.applied_on :
      catalog.checked_on ? "内置费率 · " + catalog.checked_on + " 核对" : "使用内置费率";
    byId("catalog-count").textContent = digits.format(catalog.rates.length) + " 项";
    byId("catalog-note").textContent = "按 API 发布日期从新到旧排列，日期未知的排在最后。美元 / 百万 Token。点模型名查看官方出处。";
    byId("unpriced-count").textContent = "全部时间 · " + priceText(catalog.unpriced?.calls) + " 次";
    renderUnpriced();
    renderRates();
  } catch {
    if (ticket !== catalogRequest) return;
    catalog = null;
    byId("reset-rate").disabled = true;
    if (!prefs?.usd_cny_date) byId("fx-reference").textContent = "暂时无法读取内置参考汇率。";
    byId("catalog-date").textContent = "暂时无法读取，请重新展开费率表。";
    byId("catalog-count").textContent = "";
    byId("rate-rows").replaceChildren();
    byId("unpriced-count").textContent = "暂时无法读取";
    byId("unpriced-table").hidden = true;
    byId("unpriced-note").textContent = "无法读取未估价调用，重新展开可重试。";
    byId("catalog-note").textContent = "暂时无法读取费率，重新展开可重试。";
  } finally { if (ticket === catalogRequest) loadingCatalog = false; }
}

function priceMessage(message, error = false) {
  byId("price-result").hidden = false;
  byId("price-message").textContent = message;
  byId("price-message").toggleAttribute("data-error",error);
}

function clearPricePreview() {
  priceToken = null;
  byId("price-preview").hidden = true;
  byId("price-changes").replaceChildren();
}

function renderPriceCheck(data) {
  const {sources, changes, checked_on, affected_calls, token} = data;
  byId("price-sources").replaceChildren(...sources.map(source => {
    const row = document.createElement("span");
    row.append(sourceLink(source.label,source.url), " " + (source.error || digits.format(source.count) + " 项"));
    row.toggleAttribute("data-error", !!source.error);
    return row;
  }));
  const date = checked_on ? checked_on + " · " : "";
  if (!changes.length) {
    priceMessage(date + "已核对的费率没有变化。");
    return;
  }
  const rows = changes.map(change => {
    const row = document.createElement("tr");
    const name = rateName(change);
    if (!change.before) name.append(item("small","新增费率"));
    row.append(name);
    for (const key of ["input","cached","output"]) {
      const cell = document.createElement("td");
      const value = priceText(change.after[key]);
      if (change.before && change.before[key] !== change.after[key]) {
        cell.append(item("del",priceText(change.before[key])),item("strong",value));
      } else cell.textContent = value;
      row.append(cell);
    }
    return row;
  });
  byId("price-changes").replaceChildren(...rows);
  priceMessage(date + digits.format(rows.length) + " 项费率有变，预计影响 " + digits.format(affected_calls) + " 次历史调用。");
  priceToken = token;
  byId("price-preview").hidden = false;
  if (page === "pricing") byId("price-result").scrollIntoView({block:"nearest"});
}

async function updatePrices(apply) {
  const check = byId("check-prices");
  if (check.disabled || (apply && !priceToken)) return;
  const body = apply ? {token:priceToken} : {};
  check.disabled = true;
  byId("apply-prices").disabled = byId("dismiss-prices").disabled = true;
  if (!apply) {
    clearPricePreview();
    byId("price-sources").replaceChildren();
  }
  priceMessage(apply ? "正在更新费率并重估历史调用…" : "正在核对官方费率…");
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), apply ? 120000 : 35000);
  try {
    const data = await request("/api/pricing/" + (apply ? "apply" : "check"), {
      method:"POST", headers:{"Content-Type":"application/json","X-Antidex-Request":"1"},
      body:JSON.stringify(body), signal:controller.signal
    });
    if (!apply) {
      renderPriceCheck(data);
      return;
    }
    clearPricePreview();
    priceMessage("费率已更新，已重估 " + digits.format(data.updated_calls) + " 次历史调用。");
    sendNative("refreshMenu", {settings:prefs});
    readDashboard();
    await readCatalog(true);
  } catch (error) {
    const unknown = controller.signal.aborted || error instanceof TypeError;
    const message = apply ? "暂时无法确认更新结果，请重新打开计价页查看。" : "检查未完成，已保留现有费率。请稍后重试。";
    priceMessage(unknown ? message : error.message,true);
    if (apply) {
      clearPricePreview();
      await readCatalog(true);
    }
  } finally {
    clearTimeout(timeout);
    check.disabled = false;
    byId("apply-prices").disabled = !priceToken;
    byId("dismiss-prices").disabled = false;
    if (apply && page === "pricing") check.focus({preventScroll:true});
  }
}

function requestLogin(enabled) {
  loginPending = true;
  renderNative();
  if (!sendNative("login", {enabled})) {
    loginPending = false;
    showError("无法连接系统登录项设置。");
    renderNative();
    return;
  }
  clearTimeout(loginTimer);
  loginTimer = setTimeout(() => {
    loginPending = false;
    sendNative("nativeState");
    renderNative();
  }, 12000);
}

function renderUpdate({current, latest, available, checking, error, checkedAt, autoInstall, installing, ready, installError}) {
  byId("app-update").hidden = false;
  byId("app-version").textContent = current;
  byId("check-updates").disabled = checking;
  const busy = !!(installing || ready);
  const canInstall = typeof autoInstall === "boolean";
  byId("updates-heading").hidden = byId("auto-install-row").hidden = !canInstall;
  byId("auto-install").checked = autoInstall === true;
  byId("auto-install").disabled = busy;
  const release = byId("open-release");
  const fallback = installError || !canInstall;
  release.hidden = !available || busy;
  release.dataset.action = fallback ? "openRelease" : "installUpdate";
  release.textContent = fallback ? "去 GitHub 下载" : "安装更新";
  const status = byId("update-status");
  status.toggleAttribute("data-error", !busy && !checking && !!(installError || error));
  status.title = checkedAt ? "上次检查 " + new Date(checkedAt * 1000).toLocaleString("zh-CN") : "";
  if (ready) status.textContent = "更新已就绪，收起面板并关闭所有窗口后自动重启。";
  else if (installing) status.textContent = "正在下载并验证更新…";
  else if (checking) status.textContent = "正在检查更新…";
  else if (installError) status.textContent = installError;
  else if (error) status.textContent = error;
  else if (available) status.textContent = "有新版本 " + latest;
  else if (!latest) status.textContent = "尚未检查更新";
  else status.textContent = current === latest ? "已是最新版" : "最新正式版 " + latest;
}

function renderInstallation(key, status) {
  const labels = {missing:"未安装", installed:"已安装", update:"可更新", modified:key === "style" ? "本地已有指令" : "本地已修改", unavailable:"暂不可用"};
  const badge = byId(key + "-status");
  byId(key + "-section").hidden = false;
  badge.textContent = labels[status] || labels.unavailable;
  badge.dataset.state = status === "installed" ? "ok" : status === "unavailable" ? "error" : "";
  const install = byId("install-" + key);
  install.hidden = status !== "missing" && status !== "update";
  install.textContent = status === "update" ? "更新" : "安装";
  byId("uninstall-" + key).hidden = status !== "installed" && status !== "update";
  byId("reveal-" + key).hidden = status !== "modified";
  byId(key + "-actions").hidden = status === "unavailable";
}

function renderSkill({status, message}) {
  renderInstallation("skill", status);
  byId("skill-message").textContent = message || (status === "modified" ? "已保留本地文件，不会自动覆盖。" :
    status === "unavailable" ? "无法读取 CUskill，请检查安装目录的权限或符号链接。" : "");
}

function renderStyle({status, message, path, content}) {
  renderInstallation("style", status);
  byId("style-location").hidden = !path;
  byId("style-path").textContent = path || "";
  byId("style-preview").hidden = !content;
  byId("style-content").textContent = content || "";
  byId("style-message").textContent = message || (status === "modified" ? "已保留本地指令，不会覆盖或删除。" :
    status === "unavailable" ? "无法读取 Codex 全局指令，请检查文件权限。" : "");
}

window.addEventListener("antidex-native", ({detail}) => {
  if (!detail) return;
  if (native && detail.update?.current) renderUpdate(detail.update);
  if (native && detail.skill) renderSkill(detail.skill);
  if (native && detail.style) renderStyle(detail.style);
  if (native && typeof detail.setup_notice === "string") {
    byId("runtime-setup").hidden = false;
    byId("setup-note").textContent = detail.setup_notice || "查看 Python、zstd、命令行工具和本机会话。";
  }
  if (detail.error) showError(detail.error);
  if (!detail.login_status) return;
  clearTimeout(loginTimer);
  loginPending = false;
  loginStatus = detail.login_status;
  renderNative();
});

window.addEventListener("antidex-alert-permission", async ({detail}) => {
  if (!permissionPending || !detail) return;
  clearTimeout(alertTimer);
  permissionPending = false;
  if (detail.granted === true) await save({quota_alerts:true});
  else {
    showError(detail.message || "未获得通知权限，可在系统设置的「通知」中允许 Antidex。");
    render();
  }
});

byId("preferences").addEventListener("change", event => {
  const control = event.target;
  if (!control.name || ["usd_cny","quota_threshold"].includes(control.name)) return;
  let value = control.type === "checkbox" ? control.checked : control.value;
  if (control.name === "refresh_seconds") value = Number(value);
  save({[control.name]:value});
});
byId("rate-form").addEventListener("submit", event => { event.preventDefault(); save({usd_cny:byId("usd_cny").valueAsNumber}); });
const [quotaPin, quotaLeft, quotaRight] = setupQuotaWindows();
for (const [index, pick] of [byId("quota-left"), byId("quota-right")].entries()) {
  pick.addEventListener("change", () => {
    const pair = [...prefs.menu_quota_pair];
    if (pick.value === pair[1-index]) pair.reverse();
    else pair[index] = pick.value;
    save({menu_quota_pair:pair});
  });
}
byId("quota-swap").addEventListener("click", () => save({menu_quota_pair:[...prefs.menu_quota_pair].reverse()}));
byId("quota-favorites").addEventListener("click", event => {
  if (event.target.getAttribute("aria-disabled") === "true") event.preventDefault();
});
byId("quota-favorites").addEventListener("change", () => {
  save({menu_quota_favorites:[...quotaWindows.keys()].filter(key => quotaWindows.get(key).favorite.checked)});
});
byId("threshold-form").addEventListener("submit", event => {
  event.preventDefault();
  const limits = {};
  for (const [key, {limit}] of quotaWindows) if (limit.value !== "") limits[key] = limit.valueAsNumber;
  save({quota_threshold:byId("quota_threshold").valueAsNumber, quota_thresholds:limits});
});
byId("clear-thresholds").addEventListener("click", () => {
  thresholdEdited = true;
  for (const {limit} of quotaWindows.values()) limit.value = "";
});
byId("usd_cny").addEventListener("input", () => { rateEdited = true; });
byId("threshold-form").addEventListener("input", event => {
  thresholdEdited = true;
  if (event.target.id === "quota_threshold") {
    for (const {limit} of quotaWindows.values()) limit.placeholder = event.target.value;
  }
});
byId("refresh-rate").addEventListener("click", () => save({}, true));
byId("reset-rate").addEventListener("click", () => { if (catalog) save({usd_cny:catalog.default_usd_cny}); });
byId("login").addEventListener("change", event => requestLogin(event.target.checked));
byId("approve-login").addEventListener("click", () => sendNative("openLoginSettings"));
byId("show-setup").addEventListener("click", () => sendNative("showSetup"));
for (const action of ["install", "uninstall", "reveal"]) {
  byId(action + "-skill").addEventListener("click", () => {
    if (!sendNative(action + "Skill")) byId("skill-message").textContent = "无法操作 CUskill，请重新打开设置。";
  });
  byId(action + "-style").addEventListener("click", () => {
    if (!sendNative(action + "Style")) byId("style-message").textContent = "无法操作沟通风格指令，请重新打开设置。";
  });
}
byId("check-updates").addEventListener("click", () => {
  if (!sendNative("checkUpdates")) showError("无法检查更新，请重新打开设置。");
});
byId("open-release").addEventListener("click", event => {
  const action = event.currentTarget.dataset.action;
  if (!sendNative(action)) showError(action === "openRelease" ? "无法打开 GitHub 下载页。" : "无法启动更新，请重新打开设置。");
});
byId("auto-install").addEventListener("change", event => {
  const control = event.currentTarget;
  if (!sendNative("autoInstall", {enabled:control.checked})) {
    control.checked = !control.checked;
    showError("无法更改自动安装设置，请重新打开设置。");
  }
});
byId("quota_alerts").addEventListener("change", event => {
  if (!event.target.checked) { save({quota_alerts:false}); return; }
  // Commit the preference only after a positive macOS authorization result.
  event.target.checked = false;
  permissionPending = true;
  showError();
  renderNative();
  if (!sendNative("requestAlerts")) {
    permissionPending = false;
    showError("请在 Antidex 菜单栏应用中启用通知。");
    renderNative();
    return;
  }
  alertTimer = setTimeout(() => {
    permissionPending = false;
    renderNative();
    showError("未收到系统通知授权结果，可再次尝试。");
  }, 90000);
});
byId("open-folder").addEventListener("click", () => {
  if (!sendNative("openData")) showError("请从菜单栏应用打开数据目录。");
});
byId("catalog").addEventListener("toggle", () => {
  if (byId("catalog").open) { readCatalog(); renderRates(); }
});
byId("unpriced").addEventListener("toggle", () => {
  if (byId("unpriced").open) { renderUnpriced(); readCatalog(true); }
});
byId("unpriced-filter").addEventListener("input",renderUnpriced);
byId("check-prices").addEventListener("click", () => updatePrices(false));
byId("apply-prices").addEventListener("click", () => updatePrices(true));
byId("dismiss-prices").addEventListener("click", () => {
  clearPricePreview();
  priceMessage("已保留现有费率。");
  byId("check-prices").focus({preventScroll:true});
});
byId("model-filter").addEventListener("input", renderRates);
byId("retry").addEventListener("click", loadPreferences);
window.addEventListener("hashchange", pane);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) { sendNative("nativeState"); readDashboard(); }
  scheduleRefresh();
});
window.addEventListener("focus", () => sendNative("nativeState"));
window.addEventListener("antidex-command", async ({detail}) => {
  if (detail !== "alerts" && detail !== "skill" && detail !== "style") return;
  await ready;
  // The address can change before a queued hashchange updates the current pane.
  const target = detail === "alerts" ? "#general" : "#sources";
  if (location.hash !== target) history.replaceState(null, "", target);
  pane();
  if (detail !== "alerts") {
    const section = byId(detail + "-section");
    section.hidden = false;
    section.scrollIntoView({block:"center"});
    return;
  }
  byId("threshold-details").open = true;
  byId("alerts-heading").scrollIntoView({block:"start"});
});
pane();
renderNative();
const ready = loadPreferences();
sendNative("nativeState");
