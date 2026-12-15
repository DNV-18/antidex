"use strict";

window.callMonitor = (() => {
  const {providers, time, dateTime, percent, count, yuan, stamp, node, coverage, source, share, turnLabel} = window.meterFormat;
  const scaledTokens = new Intl.NumberFormat("zh-CN", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const nextTokenUnit = {"": "K", K: "M", M: ""};
  const axisNumber = new Intl.NumberFormat("en", {notation: "compact", maximumSignificantDigits: 3});
  const periodNames = {hour: "近 1 小时", day: "今天", week: "额度周", all: "全部时间", custom: "自定义"};
  const sortNames = {time: "时间", tokens: "Token", cost: "金额"};
  const metrics = {tokens: "Token", cost: "金额", calls: "调用次数", uncached: "未缓存输入", cache_rate: "缓存命中率"};
  const metricCoverage = {tokens: "token_calls", cost: "priced_calls", uncached: "uncached_calls", cache_rate: "cache_calls"};
  const historyLimit = 2000;
  const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
  const two = value => String(value).padStart(2, "0");
  const $ = id => document.getElementById(id);

  let scrollRoot, onUpdate, onResize, onError, onStateChange, observer, callList, sessionList;
  let visible = false, preloading = false, firstVisit = true;
  let savedPosition = {top: 0, anchor: null, scope: null}, restoreTarget, restoreRun;
  let period = "day", provider = "all", customRange;
  let detailSort = "time", pendingSort = null, detailGroup = null, detailBucket = null, drillCycle = null;
  let historyView = "calls", detailSession = null, detailSessionName = null;
  let chartMetric = "tokens", comparison = null;
  let sessionSearch = "", searchTimer, exporting = false, exportTimer;
  let overviewScope = null, overviewSignature = null, cachedOverview = null;
  let tokenUnit = "", lastTokenTotal = null;
  let picker = null, calendarDay, periodDropdown, metricDropdown;
  let query = null, headRequest, pageRequest, cursor = null, headSignature, cycleSignature;
  let pageFailed = false, headFailed = false, pagingFocus;
  let listLimit = historyLimit, matchCount = 0, exportCount = 0;
  const rows = [], rowIndexes = new Map();
  const draftFields = ["start-date", "start-time", "end-date", "end-time"];

  function endpointInputs(side, label) {
    return `<div class="range-endpoint">
      <label class="range-label" for="${side}-date">${label}</label>
      <div class="range-date"><input id="${side}-date" type="text" inputmode="numeric" aria-label="${label}日期" placeholder="YYYY-MM-DD" title="年-月-日，也可输入 YYYYMMDD" autocomplete="off" spellcheck="false">
        <button type="button" class="calendar-trigger" data-calendar="${side}" aria-label="选择${label}日期" title="选择${label}日期" aria-expanded="false" aria-controls="range-calendar"><svg aria-hidden="true"><use href="#calendar"/></svg></button></div>
      <input class="range-time" id="${side}-time" type="text" inputmode="numeric" aria-label="${label}时间" placeholder="HH:mm" title="24 小时时间，可键入 HH:mm 或 HHmm" autocomplete="off" spellcheck="false">
    </div>`;
  }

  function init(options) {
    ({scrollRoot, onUpdate, onResize, onError, onStateChange = () => {}} = options);
    $("monitor-view").innerHTML = `
      <div class="monitor-filters">
        <div class="filter-line">
          <button type="button" id="monitor-period" aria-label="时段"><svg aria-hidden="true"><use href="#calendar"/></svg></button>
          <div id="monitor-source" class="source-buttons" role="group" aria-label="软件筛选">
            <button type="button" class="source-button" data-provider="all" aria-pressed="true" title="显示全部软件">全部</button>
            ${Object.entries(providers).map(([key, label]) => `<button type="button" class="source-button" data-provider="${key}" title="只看 ${label}" aria-pressed="false"><img alt="" src="/${key}.svg" width="17" height="17">${label}</button>`).join("")}
          </div>
        </div>
        <form id="range-form" novalidate hidden>
          <div class="range-line">${endpointInputs("start", "开始")}${endpointInputs("end", "结束")}<button type="submit" class="range-apply">应用</button></div>
          <div id="range-calendar" class="range-calendar" role="group" aria-label="选择日期" hidden>
            <div class="calendar-toolbar"><button type="button" data-month="-1" title="上个月" aria-label="上个月"><svg aria-hidden="true" viewBox="0 0 20 20"><path d="m12 5-5 5 5 5"/></svg></button><strong id="calendar-month" aria-live="polite"></strong><button type="button" data-month="1" title="下个月" aria-label="下个月"><svg aria-hidden="true" viewBox="0 0 20 20"><path d="m8 5 5 5-5 5"/></svg></button></div>
            <div class="calendar-weekdays" aria-hidden="true"><span>一</span><span>二</span><span>三</span><span>四</span><span>五</span><span>六</span><span>日</span></div><div class="calendar-days"></div>
          </div>
          <p id="range-error" role="alert" hidden></p>
        </form>
      </div>
      <section class="monitor-summary" aria-labelledby="monitor-heading">
        <h2 id="monitor-heading" class="sr-only">时段总览</h2><div id="monitor-cycles" hidden></div>
        <dl class="metrics">
          <div>
            <dt><label for="monitor-tokens">Token 总量 <span aria-hidden="true">⇄</span></label></dt>
            <dd><button type="button" id="monitor-tokens" disabled>—</button></dd>
          </div>
          <div><dt>调用次数</dt><dd id="monitor-calls">—</dd></div>
          <div><dt>API 等价估算</dt><dd id="monitor-cost">—</dd></div>
        </dl>
        <div class="chart-heading">
          <h3 id="chart-title" hidden><button type="button" id="chart-metric" aria-label="趋势指标"></button></h3>
          <p id="monitor-coverage" class="sub" hidden></p>
          <button type="button" id="compare-toggle" aria-expanded="false" aria-controls="comparison">详细对比</button>
        </div>
        <div class="chart" id="monitor-chart"></div>
        <div id="comparison" hidden>
          <div class="compare-period" role="group" aria-label="周期对比">
            <button type="button" data-compare="day">今日与昨日同期</button>
            <button type="button" data-compare="week">近 7 天与前 7 天</button>
          </div>
          <div id="compare-body" aria-live="polite"></div>
        </div>
        <details class="model-summary" id="monitor-models" hidden><summary><svg aria-hidden="true"><use href="#models"/></svg>按模型和档位查看</summary><div id="model-rows"></div></details>
      </section>
      <section class="monitor-history" aria-labelledby="history-heading">
        <div class="history-head">
          <div id="history-heading" role="group" aria-label="查看明细">
            <button type="button" id="calls-toggle" aria-controls="monitor-records" aria-pressed="true">调用记录<span id="history-count"></span></button>
            <button type="button" id="session-toggle" aria-controls="session-pane" aria-pressed="false">会话汇总<span id="session-count" hidden></span></button>
          </div>
          <div class="detail-sort" id="detail-sort" role="group" aria-label="调用排序">
            ${Object.entries(sortNames).map(([key, label]) => `<button type="button" data-sort="${key}" aria-pressed="${key === "time"}" title="${label}降序">${label}</button>`).join("")}
          </div>
          <button id="export-csv" type="button" class="icon-button" title="导出筛选结果为 CSV" aria-label="导出筛选结果为 CSV" disabled>
            <svg aria-hidden="true" viewBox="0 0 20 20"><path d="M10 2v10m-4-4 4 4 4-4M3 12v4a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-4"/></svg>
          </button>
        </div>
        <p class="sub" id="export-feedback" role="status" hidden></p>
        <div id="session-scope" hidden>
          <input type="search" id="session-search" maxlength="120" autocomplete="off" spellcheck="false" placeholder="搜索会话名称或 ID" aria-label="搜索会话名称或 ID">
          <span id="session-order"></span>
        </div>
        <div id="detail-filters" class="detail-filters" hidden></div>
        <p id="detail-subtotal" class="sub" hidden></p>
        <div id="monitor-records"></div>
        <div id="session-pane" hidden><p id="session-coverage" class="sub" hidden></p><div id="session-records"></div></div>
        <p id="history-empty" class="empty" hidden></p>
        <div id="load-more"><span class="load-state" role="status"></span><button type="button" class="load-button" hidden>加载更多</button><button type="button" id="session-more" class="load-button" hidden>加载更多会话</button></div>
      </section>`;
    callList = new window.VirtualList({host: $("monitor-records"), scrollRoot, estimateHeight: 51, renderRow: renderTurn, onSizeChange: onResize});
    sessionList = new window.VirtualList({host: $("session-records"), scrollRoot, estimateHeight: 66, renderRow: renderSession, onSizeChange: onResize});
    for (const id of ["monitor-records", "session-records"]) $(id).addEventListener("keydown", moveRowFocus);
    bindFilters();
    $("history-heading").addEventListener("click", event => {
      const button = event.target.closest("button");
      if (!button || button.getAttribute("aria-pressed") === "true") return;
      historyView = button.id === "session-toggle" ? "sessions" : "calls";
      changeDetails(true);
    });
    $("detail-sort").addEventListener("click", event => {
      const sort = event.target.closest("[data-sort]")?.dataset.sort;
      if (!sort || sort === detailSort) return;
      detailSort = sort;
      changeDetails(false);
    });
    const search = $("session-search");
    search.addEventListener("input", event => {
      clearTimeout(searchTimer);
      if (event.isComposing) return;
      $("export-csv").disabled = true;
      searchTimer = setTimeout(applySearch, search.value ? 220 : 0);
    });
    search.addEventListener("compositionend", applySearch);
    search.addEventListener("keydown", event => {
      if (event.key === "Enter" && !event.isComposing) { event.preventDefault(); applySearch(); }
    });
    $("export-csv").addEventListener("click", exportCSV);
    window.addEventListener("antidex-export", event => finishExport(event.detail));
    const metricIcons = {tokens: "models", cost: "metric-cost", calls: "metric-calls", uncached: "metric-input", cache_rate: "metric-rate"};
    metricDropdown = new Dropdown($("chart-metric"), Object.entries(metrics).map(([key, label]) =>
      [key, (key === "tokens" ? "Token " : label) + "趋势", metricIcons[key]]));
    $("chart-metric").addEventListener("change", event => {
      chartMetric = event.target.value;
      if (cachedOverview) renderChart(cachedOverview, cachedOverview.cycles);
      onResize(); onStateChange();
    });
    $("compare-toggle").addEventListener("click", () => selectComparison(comparison ? null : "day"));
    $("comparison").addEventListener("click", event => {
      const mode = event.target.closest("[data-compare]")?.dataset.compare;
      if (mode && mode !== comparison) selectComparison(mode);
    });
    $("detail-filters").addEventListener("click", event => {
      const button = event.target.closest("[data-clear]");
      if (!button) return;
      if (button.dataset.clear === "group") detailGroup = null;
      else if (button.dataset.clear === "bucket") detailBucket = null;
      else { detailSession = null; detailSessionName = null; }
      changeDetails(true);
    });
    scrollRoot.addEventListener("scroll", dismissChartTip, {passive: true});
    window.addEventListener("blur", dismissChartTip);
    window.addEventListener("resize", dismissChartTip);
    const total = $("monitor-tokens");
    total.addEventListener("click", () => {
      tokenUnit = nextTokenUnit[tokenUnit];
      renderTokenTotal(lastTokenTotal, false);
      onResize(); onStateChange();
    });
    total.addEventListener("animationend", event => {
      if (event.animationName === "token-fold-in" && total.contains(event.target)) finishTokenFlip();
    });
    reducedMotion.addEventListener("change", finishTokenFlip);
    document.addEventListener("visibilitychange", () => { if (document.hidden) finishTokenFlip(); });
    $("range-form").addEventListener("submit", applyRange);
    $("range-form").addEventListener("input", () => { clearRangeError(); onStateChange(); });
    for (const type of ["wheel", "pointerdown", "keydown"]) {
      scrollRoot.addEventListener(type, cancelRestore, {passive: true, capture: true});
    }
    $("load-more").addEventListener("click", event => { if (event.target.closest("button")) headFailed ? refresh() : loadMore(); });
    $("monitor-models").addEventListener("toggle", () => { if (visible) { onResize(); onStateChange(); } });
    if (window.IntersectionObserver) {
      observer = new IntersectionObserver(entries => {
        if (entries.some(entry => entry.isIntersecting) && !restoreTarget && !pageFailed) loadMore();
      }, {root: scrollRoot, rootMargin: "0px 0px 100px"});
    } else {
      scrollRoot.addEventListener("scroll", () => {
        if (!restoreTarget && !pageFailed && scrollRoot.scrollHeight - scrollRoot.scrollTop - scrollRoot.clientHeight < 100) loadMore();
      }, {passive: true});
    }
  }

  function applySearch() {
    clearTimeout(searchTimer);
    const value = $("session-search").value.trim();
    if (value === sessionSearch) { exportControl(); return; }
    sessionSearch = value;
    if (inSessions() && visible) changeDetails(false);
  }

  function exportControl() {
    const button = $("export-csv");
    const label = "导出全部匹配的" + (inSessions() ? "会话汇总" : "模型调用明细") + "为 CSV";
    button.disabled = exporting || !!pendingSort || !matchCount || !query || (inSessions() && $("session-search").value.trim() !== sessionSearch);
    button.title = label; button.setAttribute("aria-label", label);
  }
  function exportMessage(text) {
    clearTimeout(exportTimer);
    $("export-feedback").textContent = text;
    $("export-feedback").hidden = !text;
    onResize();
  }
  function finishExport(state) {
    exporting = false; exportControl();
    const messages = {saved: "CSV 已保存", download: "已开始下载 CSV", failed: "CSV 导出失败，请重试。"};
    exportMessage(messages[state] || "");
    if (state !== "failed") exportTimer = setTimeout(() => exportMessage(""), 2400);
  }
  async function exportCSV() {
    if (exporting || !query || !matchCount) return;
    exporting = true; exportControl();
    exportMessage("正在导出全部 " + count(exportCount) + (inSessions() ? " 个会话…" : " 条调用…"));
    const params = Object.fromEntries(requestParams(query));
    const native = window.webkit?.messageHandlers?.antidex;
    try {
      if (native) { native.postMessage({action: "exportCSV", params}); return; }
      const response = await fetch("/api/export", {method: "POST",
        headers: {"Content-Type": "application/json", "X-Antidex-Request": "1"}, body: JSON.stringify(params)});
      if (!response.ok || !response.headers.get("Content-Type")?.startsWith("text/csv")) throw Error();
      const url = URL.createObjectURL(await response.blob());
      const a = node("a"); a.href = url;
      a.download = "Antidex-" + (params.view === "sessions" ? "会话" : "调用") + "-" + dayString(new Date()) + ".csv";
      document.body.append(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 30000);
      finishExport("download");
    } catch { finishExport("failed"); }
  }

  function todayRange() {
    const start = new Date();
    start.setHours(0, 0, 0, 0);
    const end = new Date(start);
    end.setDate(end.getDate() + 1);
    return {start: start.getTime() / 1000, end: end.getTime() / 1000};
  }
  function dayString(date) {
    return String(date.getFullYear()).padStart(4, "0") + "-" + two(date.getMonth() + 1) + "-" + two(date.getDate());
  }
  function inputValue(seconds) {
    const date = new Date(seconds * 1000);
    return dayString(date) + "T" + two(date.getHours()) + ":" + two(date.getMinutes());
  }
  function localDay(year, month, day) {
    const date = new Date(2000, 0, 1, 12);
    date.setFullYear(year, month, day);
    return date;
  }
  function readDate(value) {
    const text = value.trim();
    const parts = /^(\d{4})-(\d{1,2})-(\d{1,2})$/.exec(text.replaceAll("/", "-")) || /^(\d{4})(\d{2})(\d{2})$/.exec(text);
    if (!parts) return null;
    const [year, month, day] = parts.slice(1).map(Number);
    const date = localDay(year, month - 1, day);
    return year >= 1 && date.getFullYear() === year && date.getMonth() + 1 === month && date.getDate() === day ? date : null;
  }
  function readMinutes(value) {
    const parts = /^(\d{1,2}):(\d{2})$/.exec(value.trim()) || /^(\d{2})(\d{2})$/.exec(value.trim());
    if (!parts || +parts[1] > 23 || +parts[2] > 59) return null;
    return +parts[1] * 60 + +parts[2];
  }
  function minutesText(minutes) { return two(Math.floor(minutes / 60)) + ":" + two(minutes % 60); }
  function clearRangeError() {
    $("range-error").hidden = true;
    for (const input of $("range-form").querySelectorAll('[aria-invalid="true"]')) {
      input.removeAttribute("aria-invalid"); input.removeAttribute("aria-describedby");
    }
  }
  function rangeError(input, message) {
    $("range-error").textContent = message;
    $("range-error").hidden = false;
    input.setAttribute("aria-invalid", "true"); input.setAttribute("aria-describedby", "range-error");
    input.focus(); input.select(); onResize();
    return null;
  }
  function endpointSeconds(side) {
    const dateInput = $(side + "-date"), timeInput = $(side + "-time");
    const label = side === "start" ? "开始" : "结束";
    const date = readDate(dateInput.value), minutes = readMinutes(timeInput.value);
    if (!date) return rangeError(dateInput, "请输入有效的" + label + "日期，格式为 YYYY-MM-DD");
    if (minutes === null) return rangeError(timeInput, "请输入有效的" + label + "时间，格式为 HH:mm 或 HHmm");
    date.setHours(Math.floor(minutes / 60), minutes % 60, 0, 0);
    if (date.getHours() * 60 + date.getMinutes() !== minutes) return rangeError(timeInput, "本地时区没有这个时间，请重新输入");
    return date.getTime() / 1000;
  }
  function applyRange(event) {
    event.preventDefault(); closePicker(false); clearRangeError();
    const start = endpointSeconds("start");
    if (start === null) return;
    const last = endpointSeconds("end");
    if (last === null) return;
    if (last < start) {
      rangeError($("end-time"), "结束时间须等于或晚于开始时间");
      return;
    }
    setCustomRange({start, end: last + 60});
    refresh(); onResize(); onStateChange();
  }
  function writeEndpoint(side, seconds) {
    const [date, time] = inputValue(seconds).split("T");
    $(side + "-date").value = date; $(side + "-time").value = time;
  }
  function setCustomRange({start, end}) {
    // The form includes the last displayed minute. The query end is exclusive.
    customRange = {start: Math.floor(start / 60) * 60, end: Math.ceil(end / 60) * 60};
    writeEndpoint("start", customRange.start); writeEndpoint("end", customRange.end - 60);
  }
  function setPeriod(next) {
    closePicker(false); clearRangeError();
    period = next; periodDropdown.set(period);
    $("range-form").hidden = period !== "custom";
    if (period === "custom" && !customRange) setCustomRange(todayRange());
  }
  function choosePeriod(next) {
    setPeriod(next);
    if (period === "custom") {
      $("start-time").focus({preventScroll: true}); $("start-time").select();
    }
    refresh(); onResize(); onStateChange();
  }
  function openCustomRange(source, range) {
    Dropdown.dismiss(); clearTimeout(searchTimer); clearDrill();
    restoreRun = restoreTarget = overviewScope = null;
    firstVisit = false; provider = source;
    setCustomRange(range); setPeriod("custom");
    $("monitor-models").open = false;
    sessionSearch = $("session-search").value = "";
    comparison = null; historyView = "sessions"; detailSort = "tokens";
    reset(null); sourceButtons(); detailControls();
  }
  function triggerFor(which) {
    return $("range-form").querySelector('[data-calendar="' + which + '"]');
  }
  function closePicker(restore) {
    if (!picker) return false;
    const trigger = triggerFor(picker);
    $("range-calendar").hidden = true; trigger.setAttribute("aria-expanded", "false"); picker = null;
    if (restore) trigger.focus({preventScroll: true});
    onResize(); return true;
  }
  function dismissPicker() {
    if (Dropdown.dismiss() || closePicker(true) || dismissChartTip()) return true;
    if (inSessions() && document.activeElement === $("session-search") && $("session-search").value) {
      $("session-search").value = ""; applySearch(); return true;
    }
    return false;
  }
  function openPicker(which) {
    if (picker === which) { dismissPicker(); return; }
    Dropdown.dismiss(); closePicker(false); picker = which;
    triggerFor(which).setAttribute("aria-expanded", "true"); $("range-calendar").hidden = false;
    calendarDay = readDate($(which + "-date").value) || new Date();
    $("range-calendar").setAttribute("aria-label", which === "start" ? "选择开始日期" : "选择结束日期");
    renderCalendar(true);
    onResize();
  }
  function renderCalendar(focusDay) {
    const year = calendarDay.getFullYear(), month = calendarDay.getMonth();
    const first = localDay(year, month, 1), last = localDay(year, month + 1, 0);
    const field = readDate($(picker + "-date").value), selected = field && dayString(field), today = dayString(new Date());
    const fragment = document.createDocumentFragment();
    $("calendar-month").textContent = year + " 年 " + (month + 1) + " 月";
    for (let blank = (first.getDay() + 6) % 7; blank > 0; blank--) fragment.append(node("span"));
    let active;
    for (let day = 1; day <= last.getDate(); day++) {
      const button = node("button", "calendar-day", day), date = dayString(localDay(year, month, day));
      button.type = "button"; button.dataset.date = date; button.tabIndex = -1;
      button.setAttribute("aria-label", date); button.setAttribute("aria-pressed", String(date === selected));
      if (date === today) button.setAttribute("aria-current", "date");
      if (day === calendarDay.getDate()) { active = button; active.tabIndex = 0; }
      fragment.append(button);
    }
    const calendar = $("range-calendar");
    calendar.querySelector(".calendar-days").replaceChildren(fragment);
    calendar.querySelector('[data-month="-1"]').disabled = year === 1 && month === 0;
    calendar.querySelector('[data-month="1"]').disabled = year === 9999 && month === 11;
    if (focusDay) active.focus();
  }
  function shiftMonth(delta) {
    const year = calendarDay.getFullYear(), month = calendarDay.getMonth() + delta;
    const last = localDay(year, month + 1, 0).getDate();
    return localDay(year, month, Math.min(calendarDay.getDate(), last));
  }
  function calendarKeys(event) {
    if (!event.target.matches("[data-date]")) return;
    const weekday = (calendarDay.getDay() + 6) % 7;
    const moves = {ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7, Home: -weekday, End: 6 - weekday};
    let next;
    if (event.key in moves) next = localDay(calendarDay.getFullYear(), calendarDay.getMonth(), calendarDay.getDate() + moves[event.key]);
    else if (event.key === "PageUp" || event.key === "PageDown") next = shiftMonth(event.key === "PageUp" ? -1 : 1);
    else return;
    event.preventDefault();
    if (next.getFullYear() >= 1 && next.getFullYear() <= 9999) { calendarDay = next; renderCalendar(true); onResize(); }
  }
  function sourceButtons() {
    for (const item of $("monitor-source").children) {
      const selected = item.dataset.provider === provider;
      item.setAttribute("aria-pressed", String(selected));
      if (item.dataset.provider !== "all") item.title = selected ? "再点一次显示全部软件" : "只看 " + providers[item.dataset.provider];
    }
  }
  function bindFilters() {
    $("monitor-source").addEventListener("click", event => {
      const button = event.target.closest("[data-provider]");
      if (!button || (provider === "all" && button.dataset.provider === "all")) return;
      provider = provider === button.dataset.provider ? "all" : button.dataset.provider;
      sourceButtons(); refresh(); onStateChange();
    });
    periodDropdown = new Dropdown($("monitor-period"), Object.entries(periodNames));
    $("monitor-period").addEventListener("change", event => choosePeriod(event.target.value));
    const form = $("range-form");
    form.addEventListener("click", event => {
      const trigger = event.target.closest("[data-calendar]");
      if (trigger) { openPicker(trigger.dataset.calendar); return; }
      const monthButton = event.target.closest("[data-month]");
      if (monthButton) { calendarDay = shiftMonth(Number(monthButton.dataset.month)); renderCalendar(false); onResize(); return; }
      const day = event.target.closest("[data-date]");
      if (day) { $(picker + "-date").value = day.dataset.date; clearRangeError(); dismissPicker(); onStateChange(); }
    });
    form.addEventListener("keydown", event => {
      if (!event.target.matches(".range-time") || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
      event.preventDefault();
      const value = readMinutes(event.target.value);
      if (value === null) return;
      const step = (event.shiftKey ? 60 : 1) * (event.key === "ArrowUp" ? 1 : -1);
      event.target.value = minutesText((value + step + 1440) % 1440); event.target.select(); clearRangeError(); onStateChange();
    });
    $("range-calendar").addEventListener("keydown", calendarKeys);
    function outside(event) {
      if (picker && !$("range-calendar").contains(event.target) && !triggerFor(picker).contains(event.target)) closePicker(false);
    }
    // A click resolves its target before collapsing an inline panel moves the controls below it.
    document.addEventListener("click", outside, true);
    document.addEventListener("keyup", event => { if (event.key === "Tab") outside(event); });
    document.addEventListener("keydown", event => {
      if (event.key === "Escape" && dismissPicker()) { event.preventDefault(); event.stopPropagation(); }
    }, true);
    document.addEventListener("visibilitychange", () => { if (document.hidden) closePicker(false); });
    window.addEventListener("blur", () => closePicker(false));
  }
  function overviewParams() {
    const params = new URLSearchParams({provider});
    if (period === "week") params.set("period", "week");
    const range = period === "custom" ? customRange : period === "day" ? todayRange() : null;
    if (range) { params.set("start", range.start); params.set("end", range.end); }
    return params;
  }

  // Keep the moving bounds out of the filter identity. Pagination and CSV
  // reuse the exact hour shown by the last successful refresh.
  function requestParams(selection, end = cachedOverview?.series.at(-1)?.end) {
    const params = new URLSearchParams(selection);
    if (period === "hour") {
      params.set("start", end - 3600);
      params.set("end", end);
    }
    return params;
  }

  function isSelectedBucket(bucket) { return Boolean(detailBucket && detailBucket.ts === bucket.ts && detailBucket.end === bucket.end); }
  function selectBucket(bucket) {
    if (!Number.isFinite(bucket.ts) || !Number.isFinite(bucket.end) || bucket.ts >= bucket.end) return;
    detailBucket = isSelectedBucket(bucket) ? null : {ts: bucket.ts, end: bucket.end};
    // Pin the chart while inspecting a bar so its five minutes never drift.
    if (detailBucket && period === "hour") detailBucket.hourEnd = cachedOverview.series.at(-1).end;
    // A short or empty result can otherwise clamp scrollTop and move the chart.
    const history = $("history-heading").closest(".monitor-history");
    const needed = scrollRoot.getBoundingClientRect().bottom - history.getBoundingClientRect().top;
    history.style.minHeight = needed > 0 && scrollRoot.scrollTop > 0 ? Math.ceil(needed) + "px" : "";
    changeDetails(false);
  }
  function shortSessionId(id) { return id.length <= 25 ? id : id.slice(0, 10) + "…" + id.slice(-9); }
  function sessionFilterLabel() {
    const [provider, id] = detailSession;
    return providers[provider] + " · " + (detailSessionName || "会话 " + shortSessionId(id));
  }
  function setChipLabel(button, label) {
    button.querySelector(".chip-label").textContent = label;
    button.title = "移除筛选 · " + label;
    button.setAttribute("aria-label", button.title);
  }
  function detailControls() {
    const filters = $("detail-filters"); filters.replaceChildren();
    function chip(key, label) {
      const button = node("button", "detail-chip"); button.type = "button"; button.dataset.clear = key;
      const close = node("span", "chip-close", "×"); close.setAttribute("aria-hidden", "true");
      button.append(node("span", "chip-label"), close);
      setChipLabel(button, label); filters.append(button);
    }
    if (detailGroup) {
      const [provider, model, tier] = detailGroup;
      chip("group", source({provider, tier}) + " · " + (model || "模型未记录"));
    }
    if (detailBucket) chip("bucket", bucketLabel(detailBucket));
    if (detailSession && !inSessions()) chip("session", sessionFilterLabel());
    filters.hidden = !filters.childElementCount;
    for (const button of $("detail-sort").children) {
      button.setAttribute("aria-pressed", String(button.dataset.sort === detailSort));
    }
    const groupKey = JSON.stringify(detailGroup);
    for (const button of $("model-rows").children) button.setAttribute("aria-pressed", String(button.dataset.group === groupKey));
    for (const slot of $("monitor-chart").querySelectorAll("button.slot")) {
      slot.setAttribute("aria-pressed", String(isSelectedBucket({ts: Number(slot.dataset.start), end: Number(slot.dataset.end)})));
    }
    const sessions = inSessions();
    $("calls-toggle").setAttribute("aria-pressed", String(!sessions));
    $("session-toggle").setAttribute("aria-pressed", String(sessions));
    $("detail-sort").setAttribute("aria-label", (sessions ? "会话" : "对话") + "排序");
    $("session-order").textContent = detailSort === "time" ? "最近调用优先" : sortNames[detailSort] + " 合计从高到低";
    for (const id of ["history-count", "monitor-records"]) $(id).hidden = sessions;
    for (const id of ["session-pane", "session-count", "session-scope"]) $(id).hidden = !sessions;
  }
  function inSessions() { return historyView === "sessions"; }
  function activeList() { return $(inSessions() ? "session-records" : "monitor-records"); }
  function activeVirtualList() { return inSessions() ? sessionList : callList; }
  function activateList() {
    (inSessions() ? callList : sessionList).suspend();
    if (visible && !preloading) activeVirtualList().resume();
  }
  function clearDrill() {
    detailGroup = null; detailBucket = null; detailSession = null; detailSessionName = null; drillCycle = null;
  }
  function changeDetails(jump) {
    dismissChartTip();
    drillCycle = detailGroup || detailBucket || detailSession ? cycleSignature : null;
    detailControls(); refresh();
    if (jump) {
      $("history-heading").closest(".monitor-history").style.minHeight = "";
      const heading = $("history-heading"), filters = $("monitor-view").querySelector(".monitor-filters");
      const sticky = getComputedStyle(filters).position === "sticky" ? filters.offsetHeight : 0;
      $(inSessions() ? "session-toggle" : "calls-toggle").focus({preventScroll: true});
      scrollRoot.scrollTop += heading.getBoundingClientRect().top - scrollRoot.getBoundingClientRect().top - sticky - 8;
    }
    onStateChange(); onResize();
  }

  function columns(tag, style, title, subtitle, value, note) {
    const row = node(tag, style), left = node("span", "column"), right = node("span", "column end");
    const name = node("span", "name", title);
    name.title = title;
    left.append(name, node("span", "sub", subtitle));
    const tokens = node("span", "digits", value);
    tokens.append(node("small", "", " Tokens"));
    right.append(tokens, node("span", "sub", note));
    row.append(left, right);
    return row;
  }
  function sessionRow(row) {
    const id = row.session_id;
    const name = row.session_name || shortSessionId(id);
    const fullName = row.session_name || id;
    const label = providers[row.provider] + " · " + count(row.calls) + " 次调用";
    const byTokens = detailSort === "tokens";
    const total = cachedOverview.summary;
    const ratio = byTokens ? share(row.tokens, total.tokens) : share(row.estimated_cny, total.estimated_cny);
    const scope = ratio ? (byTokens ? "占本时段 Token " : "占本时段已估金额 ") + ratio : "";
    const button = columns("button", "session-record", name, label, count(row.tokens), yuan(row.estimated_cny));
    button.type = "button";
    button.dataset.provider = row.provider; button.dataset.sessionId = id; button.dataset.id = id; button.dataset.ts = row.last_ts;
    const first = stamp(row.first_ts, dateTime), last = stamp(row.last_ts, dateTime);
    const sameDay = dayString(new Date(row.first_ts * 1000)) === dayString(new Date(row.last_ts * 1000));
    const range = row.first_ts === row.last_ts ? first : first + " – " + (sameDay ? stamp(row.last_ts, time) : last);
    button.title = fullName + "\n" + first + " – " + last + (scope ? "\n" + scope : "");
    button.querySelector(".name").title = fullName;
    button.setAttribute("aria-label", label + "，会话 " + fullName + "，" + range + "，" + count(row.tokens) + " Tokens，" + yuan(row.estimated_cny) + "，" + scope + "，查看各轮对话");
    const date = node("span", "session-range");
    date.append(node("span", "", range));
    if (ratio) date.append(node("b", "", (byTokens ? "Token " : "金额 ") + ratio));
    button.append(date);
    const note = coverage(row);
    if (note) button.append(node("span", "session-coverage", note));
    button.addEventListener("click", () => {
      detailSession = [row.provider, id]; detailSessionName = row.session_name || null;
      historyView = "calls"; changeDetails(true);
    });
    return button;
  }
  function appendRows(events) {
    for (const row of events) {
      if (rows.length === listLimit) break;
      const id = row.provider + "/" + (inSessions() ? row.session_id : row.id);
      if (rowIndexes.has(id)) continue;
      rowIndexes.set(id, rows.length);
      rows.push({data: row, id});
    }
    activeVirtualList().setCount(rows.length);
  }
  function clearRows() {
    rows.length = 0;
    rowIndexes.clear();
    callList.clear(); sessionList.clear();
    $("history-empty").hidden = true;
  }
  function renderSession(index) {
    const button = sessionRow(rows[index].data);
    button.dataset.rowIndex = index;
    return button;
  }
  function renderTurn(index) {
    const row = rows[index].data, model = row.model || "模型未记录";
    const when = stamp(row.last_ts, period === "day" || period === "hour" ? time : dateTime);
    const calls = count(row.calls) + " 次调用";
    const name = !detailSession && row.session_name || model;
    const button = columns("button", "record turn-record", name, when + " · " + calls, count(row.tokens), yuan(row.estimated_cny));
    button.type = "button";
    button.setAttribute("aria-haspopup", "dialog");
    Object.assign(button.dataset, {rowIndex:index, provider:row.provider, id:row.id, ts:row.last_ts});
    const label = turnLabel(row);
    const title = node("span", "record-title"), text = button.querySelector(".name");
    text.replaceWith(title);
    title.append(node("span", "turn-number", label), text);
    text.title = button.title = [row.session_name, label, source(row) + " · " + model,
      stamp(row.first_ts, dateTime) + " – " + stamp(row.last_ts, dateTime), calls, coverage(row)].filter(Boolean).join("\n");
    button.setAttribute("aria-label", [providers[row.provider], label, name, when, calls,
      count(row.tokens) + " Tokens", yuan(row.estimated_cny), "打开整轮详情"].join("，"));
    const icon = node("span", "record-icon");
    icon.setAttribute("aria-hidden", "true");
    button.prepend(icon);
    button.addEventListener("click", () => {
      dismissChartTip();
      button.focus({preventScroll:true});
      const turn = {provider:row.provider, id:row.id, matched:row.calls};
      const native = window.webkit?.messageHandlers?.antidex;
      if (native) native.postMessage({action:"openTurn", ...turn});
      else {
        const popup = window.open("/turn", "_blank", "popup,width=850,height=670,resizable=yes");
        if (!popup) return onError("浏览器阻止了详情窗口，请允许弹出窗口。");
        const ready = event => {
          if (event.origin !== location.origin || event.source !== popup || event.data !== "turn-ready") return;
          window.removeEventListener("message", ready);
          popup.postMessage({turn}, location.origin);
        };
        window.addEventListener("message", ready);
        setTimeout(() => window.removeEventListener("message", ready), 10000);
      }
    });
    return button;
  }
  function moveRowFocus(event) {
    if (event.key !== "Tab" || event.altKey || event.ctrlKey || event.metaKey) return;
    const row = event.target.closest("[data-row-index]");
    if (!row) return;
    const next = Number(row.dataset.rowIndex) + (event.shiftKey ? -1 : 1);
    if (next < 0) return;
    if (next === rows.length) {
      if (cursor == null || pageFailed) return;
      event.preventDefault();
      pagingFocus = {from: event.target, index: next};
      loadMore();
      return;
    }
    if (focusRow(next)) event.preventDefault();
  }
  function focusRow(index) {
    const list = activeVirtualList(), target = list.mount(index);
    if (!target) return false;
    target.focus({preventScroll: true});
    const viewport = scrollRoot.getBoundingClientRect(), bounds = target.getBoundingClientRect();
    const top = historyViewportTop(viewport);
    if (bounds.top < top) scrollRoot.scrollTop += bounds.top - top;
    else if (bounds.bottom > viewport.bottom) scrollRoot.scrollTop += bounds.bottom - viewport.bottom;
    list.refresh();
    return true;
  }
  function hasWindow(cycle) {
    return Number.isFinite(cycle.start) && Number.isFinite(cycle.end) && cycle.start < cycle.end;
  }
  function cycleKey(data) {
    if (period !== "week") return null;
    const groups = (data.cycles || []).map(c => [c.provider, c.group, c.start, c.end]);
    return JSON.stringify([data.cycle_key, groups.sort()]);
  }
  function renderCycles(cycles) {
    const host = $("monitor-cycles");
    host.replaceChildren(); host.hidden = period !== "week";
    if (host.hidden) return;
    const list = node("dl");
    for (const cycle of cycles) {
      const providerName = providers[cycle.provider];
      const name = cycle.group && cycle.group !== providerName ? providerName + " · " + cycle.group : providerName;
      const row = node("div", "cycle-window");
      row.dataset.provider = cycle.provider;
      let value = "周重置时间待同步";
      if (hasWindow(cycle)) {
        value = bucketLabel({ts: cycle.start, end: cycle.end}, true);
      }
      row.append(node("dt", "", name), node("dd", "", value));
      list.append(row);
    }
    host.append(list);
    const covered = cycles.filter(hasWindow).length;
    if (!covered) host.append(node("p", "cycle-note", "周重置时间待同步，暂无法统计额度周用量。"));
    else if (covered < cycles.length) host.append(node("p", "cycle-note", "仅汇总已同步周重置时间的额度组。"));
  }
  function bucketLabel({ts, end}, showBounds = false) {
    const start = new Date(ts * 1000), stop = new Date(end * 1000);
    const startDay = dayString(start), stopDay = dayString(stop);
    const midnight = date => !(date.getHours() || date.getMinutes() || date.getSeconds() || date.getMilliseconds());
    if (!showBounds && startDay !== stopDay && midnight(start) && midnight(stop)) {
      const lastDay = dayString(new Date(stop.getTime() - 1));
      return startDay === lastDay ? startDay : startDay + " 至 " + lastDay;
    }
    const seconds = start.getSeconds() || stop.getSeconds() || start.getMilliseconds() || stop.getMilliseconds();
    function clock(date) {
      let label = two(date.getHours()) + ":" + two(date.getMinutes());
      if (seconds) label += ":" + two(date.getSeconds());
      if (date.getMilliseconds()) label += "." + String(date.getMilliseconds()).padStart(3, "0");
      return label;
    }
    const endDay = showBounds && start.getFullYear() === stop.getFullYear() ? stopDay.slice(5) : stopDay;
    return startDay + " " + clock(start) + " – " + (startDay === stopDay ? "" : endDay + " ") + clock(stop);
  }
  function dismissChartTip() {
    const tip = $("chart-tooltip");
    if (!tip) return false;
    $("monitor-chart").querySelector("[aria-describedby]")?.removeAttribute("aria-describedby");
    tip.remove();
    return true;
  }
  function metricValue(row, key) {
    return row?.[key === "cost" ? "estimated_cny" : key];
  }
  function metricText(row, key) {
    const value = metricValue(row, key);
    if (!Number.isFinite(value)) return "—";
    const part = row[metricCoverage[key]] < row.calls ? "已知 " : "";
    if (key === "cost") return part + yuan(value);
    if (key === "cache_rate") return part + percent.format(value) + "%";
    return part + count(value);
  }
  function comparisonControls() {
    $("compare-toggle").setAttribute("aria-expanded", String(Boolean(comparison)));
    $("comparison").hidden = !comparison;
    for (const btn of $("comparison").querySelectorAll("[data-compare]")) {
      btn.setAttribute("aria-pressed", String(btn.dataset.compare === comparison));
    }
    $("compare-body").textContent = comparison ? "正在读取…" : "";
  }
  function selectComparison(mode) {
    comparison = mode; comparisonControls(); onResize(); onStateChange();
    if (mode) {
      headRequest?.abort(); headRequest = null;
      refresh();
    }
  }
  function renderComparison(data) {
    if (!comparison || !data) return;
    const {current, previous} = data;
    const day = comparison === "day";
    const dateLabel = row => dayString(new Date(row.start * 1000)).slice(5) + " 至 " +
      dayString(new Date(row.end * 1000 - 1)).slice(5);
    const where = providers[provider] || "全部软件";
    const times = day ? "截至 " + time.format(new Date(current.end * 1000)) : dateLabel(current) + " 对比 " + dateLabel(previous);
    const note = node("p", "sub", where + " · " + times);
    const table = node("table");
    const heading = table.createTHead().insertRow();
    for (const label of ["指标", day ? "今天" : "近 7 天", day ? "昨天同期" : "前 7 天", "变化"]) {
      const cell = node("th", "", label); cell.scope = "col"; heading.append(cell);
    }
    const body = table.createTBody();
    for (const [key, name] of Object.entries(metrics)) {
      const row = body.insertRow(), label = node("th", "", name);
      label.scope = "row"; row.append(label);
      const now = metricValue(current, key), before = metricValue(previous, key);
      const known = [current, previous].every(part => !(part[metricCoverage[key]] < part.calls));
      let delta = "—";
      if (known && Number.isFinite(now) && Number.isFinite(before) && (before > 0 || key === "cache_rate")) {
        const change = key === "cache_rate" ? now - before : 100 * (now - before) / before;
        delta = (change > 0 ? "+" : "") + percent.format(change) + (key === "cache_rate" ? " 点" : "%");
      }
      row.append(node("td", "", metricText(current, key)), node("td", "", metricText(previous, key)), node("td", "", delta));
    }
    $("compare-body").replaceChildren(note, table);
  }
  function showChartTip(slot, bucket, windows) {
    if (slot.hasAttribute("aria-describedby")) return;
    dismissChartTip();
    const host = $("monitor-chart"), tip = node("div", "chart-tooltip");
    tip.id = "chart-tooltip";
    tip.setAttribute("role", "tooltip");
    tip.append(node("strong", "chart-tip-period", bucketLabel(bucket)));
    for (const [key, label] of Object.entries(metrics)) {
      const line = node("div", "chart-tip-line");
      line.append(node("span", "", key === "cost" ? "API 等价估算" : label), node("b", "", metricText(bucket, key)));
      if (key === chartMetric) line.classList.add("current");
      tip.append(line);
    }
    if (windows.length > 1) {
      for (const cycle of windows) {
        const ts = Math.max(bucket.ts, cycle.start), end = Math.min(bucket.end, cycle.end);
        if (ts >= end || (ts === bucket.ts && end === bucket.end)) continue;
        const line = node("div", "chart-tip-line");
        line.append(node("span", "", cycle.group || providers[cycle.provider]), node("b", "", bucketLabel({ts, end})));
        tip.append(line);
      }
    }
    const note = coverage(bucket);
    if (note) tip.append(node("div", "chart-tip-note", note));
    host.append(tip);
    slot.setAttribute("aria-describedby", tip.id);

    const box = host.getBoundingClientRect(), anchor = slot.getBoundingClientRect();
    const view = scrollRoot.getBoundingClientRect(), {width, height} = tip.getBoundingClientRect();
    const clamp = (value, low, high) => Math.max(low, Math.min(value, high));
    const x = clamp(anchor.left + (anchor.width - width) / 2, box.left, box.right - width);
    const above = anchor.top - height - 5;
    const y = clamp(above >= view.top + 3 ? above : anchor.bottom + 5, view.top + 3, view.bottom - height - 3);
    tip.style.left = Math.round(x - box.left) + "px";
    tip.style.top = Math.round(y - box.top) + "px";
  }
  function renderChart(data, cycles) {
    const host = $("monitor-chart"), series = data.series;
    const slotStart = slot => {
      if (!slot || period !== "hour") return slot?.dataset.start;
      const index = Array.from(slot.parentNode.children).indexOf(slot);
      return String(series[index]?.ts);
    };
    const focused = host.contains(document.activeElement) ? slotStart(document.activeElement) : null;
    const hovered = slotStart(host.querySelector(".slot:hover[aria-describedby]"));
    host.replaceChildren();
    const title = $("chart-title");
    title.hidden = !series.length || (period !== "week" && period !== "hour" && !data.summary.calls);
    if (title.hidden) { metricDropdown.close(); return; }
    const hourly = series.every(bucket => bucket.end - bucket.ts === 3600);
    metricDropdown.set(chartMetric);
    const isRate = chartMetric === "cache_rate";
    const bars = node("div", "chart-bars"), axis = node("div", "axis"), key = node("div", "chart-key");
    const sources = provider === "all" ? Object.keys(providers) : [provider];
    const windows = period === "week" ? cycles.filter(hasWindow) : [];
    const shown = period === "week" ? sources.filter(name => windows.some(c => c.provider === name)) : sources;
    // Round up to two significant digits, keeping the midpoint an integer for small totals.
    const peak = Math.max(0, ...series.map(bucket => metricValue(bucket, chartMetric) || 0));
    const step = Math.max(chartMetric === "cost" ? 1e-12 : 2, 10 ** (Math.floor(Math.log10(peak)) - 1));
    const max = isRate ? 100 : Math.ceil(peak / step) * step;
    const scale = node("div", "chart-scale");
    scale.setAttribute("aria-hidden", "true");
    if (max) {
      for (const value of [max, max / 2, 0]) {
        const amount = value && value < .001 ? "<.001" : axisNumber.format(value).replace("K", "k");
        scale.append(node("span", "", (chartMetric === "cost" ? "¥" : "") + amount + (isRate ? "%" : "")));
      }
    }
    bars.setAttribute("role", "group");
    bars.setAttribute("aria-label", metrics[chartMetric] + "趋势，选择时间段可筛选明细");
    const entry = series.find(bucket => String(bucket.ts) === focused) || series.find(isSelectedBucket) ||
      series.find(bucket => bucket.calls) || series[0];
    for (const bucket of series) {
      const slot = node("button", "slot"), bar = node("span", "bar");
      slot.type = "button"; slot.tabIndex = bucket === entry ? 0 : -1;
      slot.dataset.start = bucket.ts; slot.dataset.end = bucket.end;
      slot.setAttribute("aria-label", bucketLabel(bucket) + "，" + metrics[chartMetric] + " " + metricText(bucket, chartMetric));
      slot.setAttribute("aria-pressed", String(isSelectedBucket(bucket)));
      slot.addEventListener("pointerenter", () => showChartTip(slot, bucket, windows));
      slot.addEventListener("focus", () => {
        bars.querySelector('[tabindex="0"]').tabIndex = -1;
        slot.tabIndex = 0;
        showChartTip(slot, bucket, windows);
      });
      slot.addEventListener("blur", () => { if (slot.hasAttribute("aria-describedby")) dismissChartTip(); });
      slot.addEventListener("click", () => { dismissChartTip(); selectBucket(bucket); });
      const value = metricValue(bucket, chartMetric);
      if (value > 0) {
        bar.style.height = 100 * value / max + "%";
        if (isRate) bar.classList.add("cache-bar");
        else for (const name of shown) {
          const amount = bucket.metrics_by_provider?.[name]?.[chartMetric];
          if (!(amount > 0)) continue;
          const segment = node("i");
          segment.dataset.provider = name;
          segment.style.flexGrow = amount / value;
          bar.append(segment);
        }
      } else if (bucket.calls) slot.classList.add(value == null ? "unknown" : "zero");
      slot.append(bar); bars.append(slot);
    }
    bars.addEventListener("pointerleave", dismissChartTip);
    bars.addEventListener("keydown", event => {
      const slot = event.target;
      const target = {ArrowLeft: slot.previousElementSibling, ArrowRight: slot.nextElementSibling,
                      Home: bars.firstElementChild, End: bars.lastElementChild};
      if (!Object.hasOwn(target, event.key)) return;
      event.preventDefault();
      target[event.key]?.focus({preventScroll: true});
    });
    if (period === "hour") {
      for (const minutes of [0, 15, 30, 45, 60]) {
        axis.append(node("span", "", stamp(series[0].ts + minutes * 60, time).slice(0, 5)));
      }
      axis.classList.add("day-axis");
    } else if (period === "day" && hourly && series.length === 24) {
      for (const hour of [0, 6, 12, 18, 24]) axis.append(node("span", "", two(hour) + ":00"));
      axis.classList.add("day-axis");
    } else {
      const last = series.length - 1;
      for (const index of new Set([0, Math.floor(last / 2), last])) axis.append(node("span", "", series[index].label));
    }
    if (isRate) {
      const label = node("span", "", "缓存读取 / 已知输入");
      label.append(node("b", "", metricText(data.metric_totals.all, chartMetric)));
      key.append(label);
      key.title = "各时段按已知输入 Token 加权计算，缺少缓存数据时显示横线。";
    } else {
      for (const name of shown) {
        const label = node("span", "", providers[name]);
        label.dataset.provider = name;
        label.append(node("b", "", metricText(data.metric_totals[name], chartMetric)));
        key.append(label);
      }
    }
    host.append(scale, bars, axis, key);
    if (focused != null) bars.querySelector('[tabindex="0"]').focus({preventScroll: true});
    else if (hovered != null) {
      const slot = bars.querySelector(".slot:hover");
      if (slot?.dataset.start === hovered) showChartTip(slot, series.find(bucket => String(bucket.ts) === hovered), windows);
    }
  }
  function finishTokenFlip() {
    const total = $("monitor-tokens");
    if (!total.firstElementChild) return;
    total.textContent = total.textContent;
    total.style.setProperty("--chars", total.textContent.length);
    onResize();
  }
  function tokenTotalLabel(value) {
    if (!tokenUnit || !Number.isFinite(value)) return count(value);
    const scaled = value / (tokenUnit === "K" ? 1000 : 1000000);
    return (scaled > 0 && scaled < 0.01 ? "<0.01" : scaledTokens.format(scaled)) + tokenUnit;
  }
  function updateTokenButton(value, label) {
    const total = $("monitor-tokens");
    total.disabled = !Number.isFinite(value);
    const next = nextTokenUnit[tokenUnit] || "完整数值";
    total.title = total.disabled ? "" : count(value) + " Token · 点击切换为 " + next;
    total.setAttribute("aria-label", total.disabled ? "Token 总量暂无数据" : "Token 总量 " + label + "，切换为 " + next);
  }
  function renderTokenTotal(value, animate = true) {
    const total = $("monitor-tokens");
    const previous = animate && Number.isFinite(lastTokenTotal) ? tokenTotalLabel(lastTokenTotal) : null;
    const label = tokenTotalLabel(value);
    lastTokenTotal = value;
    updateTokenButton(value, label);
    if (total.textContent === label) return;
    total.style.setProperty("--chars", label.length);
    if (!previous || previous === label || !Number.isFinite(value) || !visible || document.hidden || reducedMotion.matches) {
      total.textContent = label;
      return;
    }

    const digits = document.createDocumentFragment();
    const length = Math.max(previous.length, label.length);
    total.style.setProperty("--chars", length);
    for (let column = 0; column < length; column++) {
      // Match units to units even when a carry adds a leading digit and a comma.
      const from = previous[column + previous.length - length] || "";
      const to = label[column + label.length - length] || "";
      if (from === to || to === "," || from === "<" || to === "<") {
        digits.append(to);
        continue;
      }
      const place = node("span", "token-place", to);
      if (!to) {
        place.dataset.retiring = from;
        place.setAttribute("aria-hidden", "true");
      }
      digits.append(place);
      if (from === ",") continue;
      const fold = node("span", "token-flip");
      fold.setAttribute("aria-hidden", "true");
      fold.dataset.from = from; fold.dataset.to = to;
      const lowerHalf = node("span", "token-old-bottom");
      lowerHalf.dataset.from = from;
      fold.append(lowerHalf); place.append(fold);
    }
    total.replaceChildren(digits);
  }
  function renderSummary(data, cycles, waiting) {
    const summary = data.summary;
    renderCycles(cycles);
    renderTokenTotal(waiting ? null : summary.tokens);
    $("monitor-calls").textContent = waiting ? "—" : count(summary.calls);
    $("monitor-cost").textContent = waiting ? "—" : yuan(summary.estimated_cny);
    for (const id of ["monitor-calls", "monitor-cost"]) $(id).style.setProperty("--chars", $(id).textContent.length);
    const note = waiting ? "" : coverage(summary, true);
    $("monitor-coverage").textContent = note; $("monitor-coverage").hidden = !note;
    renderChart(data, cycles);
    const rows = data.breakdown.map(model => {
      const row = columns("button", "model-row", model.model || "模型未记录", source(model) + " · " + count(model.calls) + " 次", count(model.tokens), yuan(model.estimated_cny));
      const group = [model.provider, model.model ?? null, model.tier ?? null];
      row.type = "button"; row.dataset.group = JSON.stringify(group);
      row.dataset.provider = model.provider;
      row.setAttribute("aria-pressed", String(row.dataset.group === JSON.stringify(detailGroup)));
      row.title = "查看此模型和档位的调用记录";
      row.addEventListener("click", () => {
        detailGroup = row.dataset.group === JSON.stringify(detailGroup) ? null : group;
        changeDetails(true);
      });
      const note = coverage(model);
      if (note) row.querySelector(".column.end").append(node("span", "sub", note));
      return row;
    });
    const models = $("model-rows");
    const focused = models.contains(document.activeElement) ? document.activeElement.dataset.group : null;
    models.replaceChildren(...rows);
    if (focused) rows.find(row => row.dataset.group === focused)?.focus({preventScroll: true});
    $("monitor-models").hidden = !rows.length;
  }
  function setMore(text, action) {
    const host = $("load-more"), callButton = host.querySelector("button"), sessionButton = $("session-more");
    const button = inSessions() ? sessionButton : callButton;
    (inSessions() ? callButton : sessionButton).hidden = true;
    host.querySelector(".load-state").textContent = text;
    button.hidden = !action;
    if (action) button.textContent = inSessions() && action === "加载更多" ? "加载更多会话" : action;
  }
  function pagination() {
    observer?.disconnect();
    if (pendingSort) { setMore("正在排序…"); return; }
    if (cursor == null) {
      if (!rows.length) setMore("");
      else if (rows.length === listLimit && matchCount > rows.length) {
        setMore("最多显示 " + count(listLimit) + (inSessions() ? " 个会话" : " 轮对话"));
      } else setMore(inSessions() ? "已显示全部会话" : "已显示全部记录");
      return;
    }
    setMore("", "加载更多");
    if (visible && !preloading && !restoreTarget) observer?.observe($("load-more"));
  }
  function cancelPage() {
    pageRequest?.abort(); pageRequest = null;
    pageFailed = false; pagingFocus = null;
    observer?.disconnect();
  }
  function cancelAll() {
    headRequest?.abort(); headRequest = null;
    cancelPage();
  }
  function reset(next, keepOverview = false) {
    cancelAll();
    pendingSort = null;
    const minHeight = keepOverview ? scrollRoot.clientHeight + "px" : "";
    if (query !== null) { restoreTarget = null; restoreRun = null; }
    savedPosition = {top: 0, anchor: null, scope: null};
    query = next; headSignature = null; cursor = null;
    headFailed = false; listLimit = historyLimit; matchCount = exportCount = 0;
    $("detail-subtotal").hidden = true; exportControl();
    if (!exporting && !$("export-feedback").hidden) exportMessage("");
    // Reserve space before clearing the virtual rows. Even reading clientHeight
    // on an empty list can clamp the scroll position before its replacement.
    for (const id of ["monitor-records", "session-records"]) $(id).style.minHeight = "";
    activeList().style.minHeight = minHeight;
    clearRows(); activateList();
    for (const id of ["history-count", "session-count", "session-coverage"]) $(id).replaceChildren();
    $("session-coverage").hidden = true;
    if (!keepOverview) {
      $("history-heading").closest(".monitor-history").style.minHeight = "";
      cycleSignature = null; overviewSignature = null; cachedOverview = null;
      if (visible) scrollRoot.scrollTop = 0;
      $("monitor-heading").textContent = period === "week" ? "额度周总览" : "时段总览";
      $("monitor-cycles").hidden = true;
      if (next === null) lastTokenTotal = null;
      updateTokenButton(null);
      for (const id of ["monitor-tokens", "monitor-calls", "monitor-cost"]) $(id).textContent = "—";
      for (const id of ["monitor-chart", "model-rows", "monitor-cycles", "monitor-coverage"]) $(id).replaceChildren();
      metricDropdown.close();
      $("monitor-models").hidden = true; $("monitor-coverage").hidden = true; $("chart-title").hidden = true;
      comparisonControls();
    }
    setMore(inSessions() ? "正在读取会话…" : "正在读取调用记录…");
    if (visible) onError("");
  }
  function acceptHead(data, signature, preservePosition) {
    const list = activeList(), sessions = inSessions();
    const position = preservePosition ? currentPosition() : null;
    const reordering = Boolean(pendingSort);
    if (reordering) {
      list.style.minHeight = list.offsetHeight + "px";
      pendingSort = null;
    }
    const focused = position && document.activeElement?.closest("[data-row-index]");
    const focusKey = focused && list.contains(focused) ? rows[Number(focused.dataset.rowIndex)]?.id : null;
    cancelPage(); headSignature = signature; cycleSignature = cycleKey(data);
    const cycles = period === "week" ? data.cycles || [] : [];
    const waiting = period === "week" && !cycles.some(hasWindow);
    cachedOverview = {summary: data.summary, breakdown: data.breakdown, series: data.series,
                      metric_totals: data.metric_totals, cycles, cycle_key: data.cycle_key};
    const totals = JSON.stringify([data.summary, data.breakdown, data.series, cycleSignature]);
    if (totals !== overviewSignature) { renderSummary(data, cycles, waiting); overviewSignature = totals; }
    const drilled = Boolean(detailGroup || detailBucket || (sessions ? sessionSearch : detailSession));
    const n = sessions ? data.session_count : data.turn_count;
    matchCount = n;
    exportCount = sessions ? n : data.detail_count;
    exportControl();
    listLimit = Number.isInteger(data.list_limit) && data.list_limit > 0 ? Math.min(historyLimit, data.list_limit) : historyLimit;
    $(sessions ? "session-count" : "history-count").textContent = waiting ? "" : count(n) + (sessions ? "" : " 轮");
    const subtotal = $("detail-subtotal");
    subtotal.hidden = !drilled || waiting;
    if (!subtotal.hidden) {
      const detailTotal = data.detail_summary || data.summary;
      const ratio = share(detailTotal.estimated_cny, data.summary.estimated_cny);
      const label = node("span", "", "筛选小计 · " + count(detailTotal.calls) + " 次 · " + count(detailTotal.tokens) + " Token");
      const money = node("strong", "", yuan(detailTotal.estimated_cny) + (ratio ? " · " + ratio : ""));
      subtotal.replaceChildren(label, money);
      money.title = "占本时段已估价金额的比例";
      const note = coverage(detailTotal);
      if (note) subtotal.append(node("small", "", note));
    }
    if (sessions) {
      $("session-coverage").hidden = waiting || !data.unknown_calls;
      $("session-coverage").textContent = data.unknown_calls ? count(data.unknown_calls) + " 次调用缺少会话 ID，未计入会话汇总。" : "";
    }
    clearRows();
    appendRows(sessions ? data.sessions : data.turns);
    // A late measurement of variable-height rows above the viewport would
    // shift the just-restored position on the following animation frame.
    if (reordering && position?.top) activeVirtualList().measureNow();
    list.style.minHeight = "";
    cursor = rows.length < listLimit ? data.next_cursor : null;
    if (!rows.length) {
      const message = waiting ? (sessions ? "同步周重置时间后显示会话" : "同步周重置时间后显示调用记录") :
        sessions && sessionSearch ? "没有匹配的会话名称或 ID" : sessions ? "当前范围内没有已记录会话 ID 的调用" :
        drilled ? "没有符合当前筛选的调用记录" : cycles.some(c => !hasWindow(c)) ? "已同步的额度组内没有调用记录" : "这段时间没有调用记录";
      $("history-empty").textContent = message;
      $("history-empty").hidden = false;
    }
    if (position) {
      const anchor = position.anchor;
      let index = anchorIndex(anchor);
      if (detailSort === "time" && index !== undefined && rowTimestamp(index) !== anchor.ts &&
          Math.abs(anchoredTop(index, anchor) - position.top) > scrollRoot.clientHeight) {
        // A new call can move an old session to the head while its neighbors stay put.
        index = firstRecordAtOrBefore(anchor.ts);
      }
      restoreScroll(position, index);
      const focusedIndex = rowIndexes.get(focusKey);
      if (focusedIndex !== undefined) activeVirtualList().mount(focusedIndex)?.focus({preventScroll: true});
    }
    pagination(); onResize();
  }
  async function fetchPage(params, request, overview = false) {
    if (overview && comparison) {
      params = new URLSearchParams(params);
      params.set("compare", comparison);
    }
    const response = await fetch("/api/monitor?" + params, {signal: request.signal, cache: "no-store"});
    if (!response.ok) throw Object.assign(new Error("HTTP " + response.status), {status: response.status});
    return response.json();
  }
  async function extendHead(data, params, request, sessions) {
    const field = sessions ? "sessions" : "turns";
    const refreshed = data[field];
    const remaining = Math.min(rows.length, listLimit) - refreshed.length;
    if (data.next_cursor == null || remaining <= 0) return;
    // Refresh the loaded range in one query. Session pagination groups the history on each request.
    params.set("cursor", data.next_cursor);
    params.set("limit", remaining);
    const page = await fetchPage(params, request);
    refreshed.push(...page[field]);
    data.next_cursor = page.next_cursor;
  }
  async function refresh(force = false) {
    if (!visible) return;
    const params = overviewParams(), base = params.toString(), scope = JSON.stringify([period, base]);
    const changedScope = overviewScope !== null && scope !== overviewScope;
    if (changedScope) { clearDrill(); detailControls(); }
    if (detailGroup) params.set("group", JSON.stringify(detailGroup));
    if (detailBucket) { params.set("bucket_start", detailBucket.ts); params.set("bucket_end", detailBucket.end); }
    const sessions = inSessions();
    if (sessions) {
      params.set("view", "sessions");
      if (sessionSearch) params.set("search", sessionSearch);
    } else {
      params.set("view", "turns");
      if (detailSession) params.set("session", JSON.stringify(detailSession));
    }
    const selection = params.toString();
    if (detailSort !== "time") params.set("sort", detailSort);
    const next = params.toString();
    if (next !== query || changedScope) {
      const previous = new URLSearchParams(query || "");
      previous.delete("sort");
      if (!changedScope && headSignature && previous.toString() === selection) {
        // Keep the displayed list in place until the new order is ready. Its
        // old page cursor must never be used with the new sort parameters.
        pendingSort ??= {query, cursor};
        cancelAll(); restoreRun = restoreTarget = null;
        query = next; cursor = null;
        pagination(); exportControl();
      } else reset(next, !changedScope && overviewSignature !== null);
    }
    overviewScope = scope;
    if (force) {
      // An in-flight query may still be reading the snapshot from before the scan.
      headRequest?.abort(); headRequest = null;
      if (restoreRun) { cancelPage(); restoreRun = null; }
    }
    if (headRequest || restoreRun) return;
    const request = new AbortController(); headRequest = request;
    try {
      const end = detailBucket?.hourEnd ?? Math.floor(Date.now() / 1000) + 1;
      const page = requestParams(query, end);
      let data;
      if (sessions) {
        // Session pages only carry groups. Moving ranges need a matching overview.
        const reuse = !force && cachedOverview && !headSignature && period !== "week" && period !== "hour" && !comparison;
        const overview = reuse ? cachedOverview : fetchPage(requestParams(base, end), request, true);
        const [totals, groups] = await Promise.all([overview, fetchPage(page, request)]);
        data = {...totals, ...groups};
      } else data = await fetchPage(page, request, true);
      if (headRequest !== request) return;
      renderComparison(data.comparison);
      if (drillCycle && drillCycle !== cycleKey(data)) { clearDrill(); detailControls(); return refresh(); }
      if (!sessions && detailSession && data.session_name && detailSessionName !== data.session_name) {
        detailSessionName = data.session_name;
        const chip = $("detail-filters").querySelector('[data-clear="session"]');
        if (chip) setChipLabel(chip, sessionFilterLabel());
      }
      const signature = JSON.stringify([data.summary, sessions ? data.sessions : data.turns, data.breakdown, data.series,
        sessions ? data.session_count : data.turn_count, data.detail_summary, data.unknown_calls]);
      if (cycleKey(data) !== cycleSignature) {
        scrollRoot.scrollTop = 0;
        acceptHead(data, signature);
      } else if (force || pendingSort || signature !== headSignature) {
        const preservePosition = Boolean(headSignature && !restoreTarget);
        if (preservePosition && (!pendingSort || activeList().getBoundingClientRect().top < scrollRoot.getBoundingClientRect().top)) {
          await extendHead(data, page, request, sessions);
        }
        if (headRequest !== request) return;
        acceptHead(data, signature, preservePosition);
      }
      headFailed = false; onError(""); onUpdate(data.panel_updated_at, data.generated_at);
    } catch (error) {
      if (headRequest !== request) return;
      if (pendingSort) {
        ({query, cursor} = pendingSort);
        pendingSort = null;
        detailSort = new URLSearchParams(query).get("sort") || "time";
        detailControls(); pagination(); exportControl(); onStateChange();
      } else if (error.status === 409 && headSignature) return; // The next poll will start from a fresh cursor.
      headFailed = !headSignature;
      if (comparison) $("compare-body").textContent = "对比读取失败，请刷新重试";
      activeList().style.minHeight = "";
      if (headFailed) setMore(sessions ? "未能读取会话汇总" : "未能读取调用记录", "重试");
      onError((sessions ? "会话汇总" : "调用监控") + "读取失败，请刷新重试");
    } finally { if (headRequest === request) headRequest = null; }
    await resumePosition();
  }
  async function loadMore() {
    if (!visible || preloading || cursor == null || pageRequest) return;
    const request = new AbortController(); pageRequest = request;
    observer?.disconnect(); pageFailed = false;
    setMore(inSessions() ? "正在读取更多会话…" : "正在读取更多记录…");
    try {
      const params = requestParams(query); params.set("cursor", cursor);
      const page = await fetchPage(params, request);
      if (pageRequest !== request) return;
      appendRows(inSessions() ? page.sessions : page.turns);
      cursor = rows.length < listLimit ? page.next_cursor : null;
      if (pagingFocus && document.activeElement === pagingFocus.from && pagingFocus.index < rows.length) focusRow(pagingFocus.index);
      pagination(); onResize();
    } catch (error) {
      if (pageRequest !== request) return;
      if (error.status === 409) {
        if (restoreTarget) { reset(query); await refresh(); return; }
        pageRequest = null;
        pagingFocus = null;
        pageFailed = true;
        setMore("", "加载更多");
        await refresh(true);
        return;
      }
      pageFailed = true; setMore("更多记录读取失败", "重试");
    } finally {
      if (pageRequest === request) { pageRequest = null; pagingFocus = null; }
    }
  }
  function positionScope() { return JSON.stringify([query, cycleSignature]); }
  function anchorIndex(anchor) { return anchor ? rowIndexes.get(anchor.provider + "/" + anchor.id) : undefined; }
  function rowTimestamp(index) { return rows[index].data.last_ts; }
  function anchoredTop(index, anchor) {
    const relative = activeList().getBoundingClientRect().top - scrollRoot.getBoundingClientRect().top;
    return scrollRoot.scrollTop + relative + activeVirtualList().offsetAt(index) - anchor.offset;
  }
  function restoreScroll(position, index) {
    scrollRoot.scrollTop = index === undefined ? position.top : anchoredTop(index, position.anchor);
    const list = activeVirtualList();
    if (index !== undefined) {
      // Settle row heights before correcting the anchor for newly inserted calls.
      list.mount(index);
      list.measureNow();
      const row = list.elementAt(index);
      if (row) scrollRoot.scrollTop += row.getBoundingClientRect().top - scrollRoot.getBoundingClientRect().top - position.anchor.offset;
    }
    list.refresh();
  }
  function hasLayout() { return scrollRoot.clientHeight > 0 && $("monitor-view").getClientRects().length > 0; }
  function firstRecordAtOrBefore(ts) {
    let low = 0, high = rows.length;
    while (low < high) {
      const mid = Math.floor((low + high) / 2);
      if (rowTimestamp(mid) <= ts) high = mid; else low = mid + 1;
    }
    return Math.min(low, rows.length - 1);
  }
  function historyViewportTop(viewport) {
    const filterBottom = $("monitor-view").querySelector(".monitor-filters").getBoundingClientRect().bottom;
    return Math.max(viewport.top, filterBottom);
  }
  function currentPosition() {
    if (restoreTarget) return restoreTarget;
    if (!visible || preloading || !overviewSignature || !hasLayout()) return savedPosition;
    activeVirtualList().refresh();
    const top = Math.max(0, scrollRoot.scrollTop), position = {top, scope: positionScope(), anchor: null};
    // When changing order, stay at the same viewport instead of following
    // an individual item to a potentially very different rank.
    if (!top || !rows.length || pendingSort) return position;
    const viewport = scrollRoot.getBoundingClientRect();
    const line = historyViewportTop(viewport), list = activeList();
    if (line >= viewport.bottom || list.getBoundingClientRect().top > line) return position;
    const row = Array.from(list.querySelectorAll("[data-row-index]")).find(element => {
      const bounds = element.getBoundingClientRect();
      return bounds.bottom > line && bounds.top < viewport.bottom;
    });
    if (row) {
      position.anchor = {provider: row.dataset.provider, id: row.dataset.id, ts: Number(row.dataset.ts),
        offset: row.getBoundingClientRect().top - viewport.top};
    }
    return position;
  }
  function snapshot() {
    if (firstVisit) return null;
    savedPosition = currentPosition();
    return {period, provider, customRange: customRange ? {...customRange} : null, chartMetric, tokenUnit, comparison,
      draft: Object.fromEntries(draftFields.map(id => [id, $(id).value])),
      detail: {view: historyView, session: detailSession, sort: detailSort, group: detailGroup, bucket: detailBucket, scope: overviewScope, cycle: drillCycle},
      // A search can contain a private session title. Never persist the query or its scroll anchor.
      modelsOpen: $("monitor-models").open, position: inSessions() && sessionSearch ? null : savedPosition};
  }
  function restore(state) {
    if (!firstVisit || !state || !Object.hasOwn(periodNames, state.period)) return false;
    firstVisit = false;
    provider = Object.hasOwn(providers, state.provider) ? state.provider : "all";
    chartMetric = Object.hasOwn(metrics, state.chartMetric) ? state.chartMetric : "tokens";
    tokenUnit = ["K", "M"].includes(state.tokenUnit) ? state.tokenUnit : "";
    comparison = ["day", "week"].includes(state.comparison) ? state.comparison : null;
    comparisonControls();
    const range = state.customRange;
    if (range && Number.isFinite(range.start) && Number.isFinite(range.end) && range.end - range.start >= 60 &&
        [range.start, range.end - 60].every(s => { const y = new Date(s * 1000).getFullYear(); return y >= 1 && y <= 9999; })) {
      setCustomRange(range);
    }
    setPeriod(state.period);
    for (const id of draftFields) if (typeof state.draft?.[id] === "string") $(id).value = state.draft[id];
    $("monitor-models").open = state.modelsOpen === true;
    sourceButtons();
    const detail = state.detail || {}, group = detail.group, bucket = detail.bucket;
    historyView = detail.view === "sessions" ? "sessions" : "calls";
    const session = detail.session;
    if (Array.isArray(session) && session.length === 2 && Object.hasOwn(providers, session[0]) &&
        (provider === "all" || session[0] === provider) && typeof session[1] === "string" && session[1].length) detailSession = [...session];
    detailSort = Object.hasOwn(sortNames, detail.sort) ? detail.sort : "time";
    if (Array.isArray(group) && group.length === 3 && Object.hasOwn(providers, group[0]) &&
        (provider === "all" || group[0] === provider) && group.slice(1).every(part => part === null || typeof part === "string")) {
      detailGroup = [...group];
    }
    if (bucket && Number.isFinite(bucket.ts) && Number.isFinite(bucket.end) && bucket.ts < bucket.end) {
      if (period !== "hour") detailBucket = {ts: bucket.ts, end: bucket.end};
      else if (Number.isFinite(bucket.hourEnd) && bucket.hourEnd >= bucket.end && bucket.hourEnd <= bucket.ts + 3600) {
        detailBucket = {ts: bucket.ts, end: bucket.end, hourEnd: bucket.hourEnd};
      }
    }
    overviewScope = typeof detail.scope === "string" ? detail.scope : null;
    drillCycle = typeof detail.cycle === "string" ? detail.cycle : null;
    detailControls();

    const p = state.position, anchor = p?.anchor;
    if (p && Number.isFinite(p.top) && p.top > 0) {
      const valid = anchor && Object.hasOwn(providers, anchor.provider) && typeof anchor.id === "string" &&
        Number.isFinite(anchor.ts) && Number.isFinite(anchor.offset);
      restoreTarget = {top: p.top, scope: typeof p.scope === "string" ? p.scope : null, anchor: valid ?
        {id: anchor.id, provider: anchor.provider, ts: anchor.ts, offset: anchor.offset} : null};
      savedPosition = restoreTarget;
    }
    return true;
  }
  function cancelRestore() {
    if (!restoreTarget || !visible) return;
    restoreTarget = null; restoreRun = null;
    savedPosition = {top: scrollRoot.scrollTop, scope: null, anchor: null};
    if (headSignature && !pageRequest && !pageFailed) pagination();
  }
  async function resumePosition() {
    if (!visible || preloading || !restoreTarget || restoreRun || !headSignature || !hasLayout()) return;
    const target = restoreTarget;
    if (target.scope && target.scope !== positionScope()) { cancelRestore(); onStateChange(); return; }
    const run = {}; restoreRun = run;
    let checkedExtraPage = false;
    try {
      while (visible && restoreRun === run) {
        const anchor = target.anchor;
        let index = anchorIndex(anchor);
        const byTime = detailSort === "time";
        if (byTime && anchor && index === undefined && rows.length && (cursor == null || rowTimestamp(rows.length - 1) < anchor.ts)) {
          // Deleted record: use the closest surviving call at or before its timestamp.
          index = firstRecordAtOrBefore(anchor.ts);
        }
        const y = index === undefined ? target.top : anchoredTop(index, anchor);
        const fits = y <= scrollRoot.scrollHeight - scrollRoot.clientHeight + 1;
        // Rankings can change after a call is priced. Search one more page beyond the saved viewport.
        const rankedFallback = !byTime && anchor && index === undefined && fits;
        if (cursor == null || ((!anchor || index !== undefined) && fits) || (rankedFallback && checkedExtraPage)) {
          restoreScroll(target, index);
          cancelRestore(); onStateChange(); return;
        }
        if (rankedFallback) checkedExtraPage = true;
        const before = cursor;
        await loadMore();
        if (pageFailed || cursor === before) return;
      }
    } finally { if (restoreRun === run) restoreRun = null; }
  }
  function show(defaultPeriod, {preload = false} = {}) {
    preloading = preload;
    if (period === "hour" && detailBucket && detailBucket.end <= Date.now() / 1000 - 3600) {
      detailBucket = null;
      detailControls();
    }
    if (visible) { activateList(); return refresh(); }
    if (firstVisit) {
      setPeriod(defaultPeriod === "week" ? "week" : "day");
      firstVisit = false;
    }
    visible = true;
    activateList();
    if (!preload) {
      if (restoreTarget) scrollRoot.scrollTop = 0;
      else restoreScroll(savedPosition, savedPosition.scope === positionScope() ? anchorIndex(savedPosition.anchor) : undefined);
    }
    if (headSignature) pagination();
    return refresh();
  }
  function hide() {
    if (!visible) return;
    Dropdown.dismiss(); finishTokenFlip(); dismissChartTip();
    savedPosition = currentPosition(); visible = false; restoreRun = null; closePicker(false); cancelAll();
    preloading = false;
    callList.suspend(); sessionList.suspend();
  }
  function resetSession() {
    hide();
    firstVisit = true; provider = "all"; customRange = null;
    clearTimeout(searchTimer);
    sessionSearch = $("session-search").value = "";
    comparison = null; chartMetric = "tokens"; tokenUnit = "";
    clearDrill(); historyView = "calls"; detailSort = "time"; overviewScope = null;
    restoreTarget = null; restoreRun = null; calendarDay = null;
    setPeriod("day"); reset(null); sourceButtons(); detailControls();
    $("range-form").reset();
    $("calendar-month").replaceChildren(); $("range-calendar").querySelector(".calendar-days").replaceChildren();
    $("monitor-models").open = false;
    if ($("monitor-view").contains(document.activeElement)) document.activeElement.blur();
  }
  return {init, show, hide, refresh, dismissPicker, snapshot, restore, resetSession, openCustomRange};
})();
