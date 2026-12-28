"use strict";

(() => {
  const $ = id => document.getElementById(id);
  const names = {codex:"Codex", antigravity:"Antigravity"};
  const states = {ok:"采集中", partial:"部分可用", missing:"未检测到", paused:"已暂停", starting:"正在读取", error:"读取异常"};
  const number = new Intl.NumberFormat("zh-CN", {maximumFractionDigits:1});
  const clock = new Intl.DateTimeFormat("zh-CN", {hour:"2-digit", minute:"2-digit", second:"2-digit", hourCycle:"h23"});
  const dateTime = new Intl.DateTimeFormat("zh-CN", {month:"2-digit", day:"2-digit", hour:"2-digit", minute:"2-digit", hourCycle:"h23"});
  const shortTime = new Intl.DateTimeFormat("zh-CN", {hour:"2-digit", minute:"2-digit", hourCycle:"h23"});
  const quotaNumber = new Intl.NumberFormat("zh-CN", {maximumFractionDigits:4});
  const paceNumber = new Intl.NumberFormat("zh-CN", {maximumFractionDigits:2});
  const media = matchMedia("(prefers-color-scheme: dark)");
  const native = window.webkit?.messageHandlers?.antidex;
  const monitor = window.callMonitor;
  let view = null, theme = "system", defaultPeriod = "day";
  let quotaRequest, quotaStamp = "", prefsRequest, interval = 15, timer, resizeFrame, lastHeight;
  let quotaThreshold = 10, quotaThresholds = {}, savedQuotaScroll = 0, restoringQuotas = false;
  const quotaHours = [2, 8, 24];
  const quotaTrends = new Map();
  let generation = null, saveTimer, writing, queued, lastSaved, closing = false;
  let panelVisible = !native, rememberPosition = true, memoryRevision = 0, preferencesRevision = 0;
  let lastUpdate = null;
  const errors = {quotas:"", monitor:""};

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }
  function send(action, extra = {}) { native?.postMessage({action, ...extra}); }
  function stamp(ts) { return dateTime.format(new Date(ts*1000)); }
  function resize() {
    if (!native) return;
    cancelAnimationFrame(resizeFrame);
    resizeFrame = requestAnimationFrame(() => {
      const height = Math.min(650, Math.ceil(document.querySelector("header").offsetHeight + $("content").scrollHeight + document.querySelector("footer").offsetHeight));
      if (height !== lastHeight) { lastHeight = height; send("resize", {height}); }
    });
  }
  function panelUpdated(scannedAt, generatedAt) {
    if (lastUpdate && (syncPhase === "posting" || syncPhase === "waiting")) return;
    // Before the first successful scan, keep the time we first loaded the ledger.
    lastUpdate = scannedAt ?? lastUpdate ?? generatedAt;
  }
  function statusBar() {
    const message = errors[view], ts = lastUpdate;
    const notice = message || syncError;
    $("notice").textContent = notice;
    $("notice").hidden = !notice;
    $("signal").className = "signal " + (notice ? "off" : ts ? "on" : "");
    const last = ts && clock.format(new Date(ts*1000));
    $("updated").textContent = notice
      ? (message ? "读取异常" : "同步异常") + (last ? " · 上次更新 " + last : "")
      : (last ? "面板更新于 " + last : "正在读取…");
    syncControls();
  }
  function applyTheme() {
    document.documentElement.dataset.theme = theme === "system" ? (media.matches ? "dark" : "light") : theme;
  }
  function applyPreferences(prefs) {
    theme = prefs.theme || "system";
    defaultPeriod = prefs.default_period === "week" ? "week" : "day";
    if (Number.isFinite(prefs.refresh_seconds)) interval = Math.max(5, prefs.refresh_seconds);
    if (Number.isFinite(prefs.quota_threshold)) {
      quotaThreshold = prefs.quota_threshold;
      quotaThresholds = prefs.quota_thresholds || {};
      for (const row of $("quota-groups").querySelectorAll("[data-percent]")) updateLowQuota(row);
      if (view === "quotas") resize();
    }
    applyTheme();
    if (!view || typeof prefs.remember_panel_position !== "boolean" || rememberPosition === prefs.remember_panel_position) return;
    rememberPosition = prefs.remember_panel_position;
    memoryRevision++;
    generation = null;
    queued = lastSaved = null;
    clearTimeout(saveTimer);
    if (!rememberPosition || !panelVisible) resetToDefaults();
    if (rememberPosition) readPanelState(false).then(scheduleSave);
  }
  function readPreferences() {
    if (prefsRequest) return prefsRequest;
    const revision = preferencesRevision;
    prefsRequest = (async () => {
      try {
        const res = await fetch("/api/settings", {cache:"no-store"});
        if (!res.ok) return;
        const prefs = await res.json();
        if (revision === preferencesRevision) applyPreferences(prefs);
      } catch { /* Each view reports its own connection status. */ }
      finally { prefsRequest = null; }
    })();
    return prefsRequest;
  }

  async function readPanelState(restore = true) {
    const revision = memoryRevision;
    try {
      const response = await fetch("/api/panel-state", {cache:"no-store"});
      if (!response.ok) return;
      const {enabled, generation:version, state} = await response.json();
      if (revision !== memoryRevision || !Number.isSafeInteger(version)) return;
      rememberPosition = enabled;
      if (!enabled) return;
      generation = version;
      if (!restore || !state) return;
      lastSaved = JSON.stringify(state);
      savedQuotaScroll = Number.isFinite(state.quotaScroll) ? Math.max(0, state.quotaScroll) : 0;
      for (const entry of Array.isArray(state.quotaTrends) ? state.quotaTrends : []) {
        if (!Array.isArray(entry) || typeof entry[0] !== "string") continue;
        const [key, hours, ts, open = true] = entry;
        if (hours === 5) quotaTrends.set(key, {open:true, hours:quotaHours[0], ts:null});
        else if (quotaHours.includes(hours)) quotaTrends.set(key, {open:open === true, hours, ts:Number.isFinite(ts) ? ts : null});
      }
      monitor.restore(state.monitor);
      return state.view;
    } catch { /* Open with the normal defaults when the saved position is unavailable. */ }
  }
  function quotaPosition() {
    return view === "quotas" && !restoringQuotas && $("content").clientHeight ? Math.max(0, $("content").scrollTop) : savedQuotaScroll;
  }
  function flushPanelState() {
    clearTimeout(saveTimer);
    if (!panelVisible || generation == null || !view) return writing;
    const trends = [...quotaTrends].map(([key,s]) => [key,s.hours,s.ts,s.open]);
    queued = JSON.stringify({view, quotaScroll:quotaPosition(), ...(trends.length && {quotaTrends:trends}), monitor:monitor.snapshot()});
    if (writing) return writing;
    if (queued === lastSaved) return;
    writing = writePanelState().finally(() => { writing = null; });
    return writing;
  }
  async function writePanelState() {
    while (queued && generation != null) {
      const body = queued, version = generation;
      queued = null;
      if (body === lastSaved) continue;
      try {
        const response = await fetch("/api/panel-state", {
          method:"POST", keepalive:true, body, signal:AbortSignal.timeout(2500),
          headers:{"Content-Type":"application/json", "X-Antidex-Request":"1", "X-Antidex-Panel-Generation":String(version)}
        });
        if (version !== generation) continue;
        if (response.ok) lastSaved = body;
        if (response.status === 409) generation = null;
      } catch { /* The next change or close retries the last position. */ }
    }
  }
  function scheduleSave() {
    if (!panelVisible || generation == null || !view || closing) return;
    clearTimeout(saveTimer);
    saveTimer = setTimeout(flushPanelState, 200);
  }
  function finishPanelState() {
    if (closing) return writing;
    closing = true;
    return flushPanelState();
  }

  function quotaLabels(q) {
    const parts = String(q.label || q.id).split(/\s+·\s+/);
    const title = parts.pop();
    const periods = {
      "Five Hour Limit Remaining":"5 小时", "5 Hour Remaining":"5 小时", "5h":"5 小时",
      "Weekly Limit Remaining":"7 天", "Weekly Remaining":"7 天", "weekly":"7 天"
    };
    const groups = {"Gemini Models":"Gemini", "Claude and GPT models":"Claude 和 GPT"};
    const prefix = parts.join(" · ");
    const group = prefix === names[q.provider] ? "" : Object.hasOwn(groups,prefix) ? groups[prefix] : prefix;
    const period = Object.hasOwn(periods,title) ? periods[title] : title || "账号额度";
    return {...q, group, period, name:group ? group + " · " + period : period};
  }
  function updateLowQuota(row) {
    const threshold = quotaThresholds[row.dataset.windowKey] ?? quotaThreshold;
    row.classList.toggle("low", Number(row.dataset.percent) <= threshold);
  }
  function isExpired(q, cutoff) {
    if (Number.isFinite(q.reset_at)) return q.reset_at <= cutoff;
    return q.window_minutes > 0 && q.ts + q.window_minutes*60 <= cutoff;
  }
  function remainingTime(seconds) {
    if (seconds < 60) return "不足 1 分钟";
    if (seconds < 3600) return Math.floor(seconds/60) + " 分钟";
    if (seconds < 86400) return Math.floor(seconds/3600) + " 小时 " + Math.floor(seconds%3600/60) + " 分钟";
    return Math.floor(seconds/86400) + " 天 " + Math.floor(seconds%86400/3600) + " 小时";
  }
  function countdown(resetAt, cutoff) {
    const span = element("span","quota-countdown","剩余 " + remainingTime(resetAt - cutoff));
    span.dataset.resetAt = resetAt;
    return span;
  }
  function quotaSamples(q, start, end) {
    const history = (q.history || []).filter(p => Number.isFinite(p.ts) && p.ts >= start && p.ts <= end);
    const measured = p => Number.isFinite(p.remaining_percent) || Number.isFinite(p.remaining_amount);
    const metric = measured(q) ? q : history.slice().reverse().find(measured) || q;
    const percent = Number.isFinite(metric.remaining_percent), unit = percent ? "%" : metric.unit || "";
    const segments = [], points = [], breaks = new Set();
    let previous = null;
    for (const p of history) {
      const value = percent ? p.remaining_percent : p.remaining_amount;
      if (!Number.isFinite(value) || (!percent && (p.unit || "") !== unit)) {
        previous = null; breaks.add("缺值或单位变化"); continue;
      }
      const point = {...p, value};
      const reason = previous && p.break_before;
      if (reason) breaks.add(reason);
      if (!previous || reason) segments.push([]);
      segments.at(-1).push(point);
      points.push(point); previous = point;
    }
    return {points, segments, breaks, percent, unit};
  }
  function trendSvg(tag, attrs) {
    const el = document.createElementNS("http://www.w3.org/2000/svg",tag);
    for (const [key,value] of Object.entries(attrs)) el.setAttribute(key,value);
    return el;
  }
  function drawForecast(panel, q) {
    const f = q.forecast;
    if (!f || f.state === "expired") return;
    const percent = Number.isFinite(q.remaining_percent);
    const remaining = percent ? q.remaining_percent : q.remaining_amount;
    const unit = percent ? "%" : q.unit ? " " + q.unit : "";
    const duration = q.reset_at - Date.now()/1000;
    const rounded = n => n > 0 && n < .01 ? "<0.01" : paceNumber.format(n);
    const amount = n => Number.isFinite(n) ? rounded(n) + unit : "—";
    const budget = element("dl","quota-forecast quota-budget");
    function metric(name, value, title) {
      const cell = element("div"), dd = element("dd","",value);
      cell.append(element("dt","",name),dd);
      if (title) cell.title = title;
      budget.append(cell);
      return dd;
    }
    const available = duration > 0 && Number.isFinite(remaining) ? remaining / Math.max(1,duration / 86400) : null;
    metric("每日可用",amount(available),"将剩余额度均摊到重置前的天数，不足一天时显示当前剩余额度。");
    metric("今日已用",amount(f.today_used),"从今天零点起累计，额度恢复后重新计算。");
    const estimate = metric("预计可用","—");
    if (f.state === "projected") {
      const short = q.window_minutes ? q.window_minutes < 1440 : duration > 0 && duration < 86400;
      const left = short ? f.hours_left : f.days_left;
      const seconds = left * (short ? 3600 : 86400);
      estimate.textContent = duration > 0 && seconds >= duration
        ? "至重置" : rounded(left) + (short ? " 小时" : " 天");
      estimate.classList.toggle("warning",duration > 0 && seconds < duration);
    } else if (f.state === "steady" && duration > 0) estimate.textContent = "至重置";
    else if (f.state === "empty") estimate.textContent = "已用完";
    else if (f.state === "paused") estimate.textContent = "已暂停";
    panel.append(budget);
  }
  function drawQuotaHistory(panel, q, cutoff, state) {
    const start = cutoff - state.hours * 3600;
    const {points, segments, breaks, percent, unit} = quotaSamples(q, start, cutoff);
    const balance = n => quotaNumber.format(n) + (percent ? "%" : unit ? " " + unit : "");
    const when = t => shortTime.format(new Date(t*1000));
    const controls = element("div","quota-ranges");
    controls.setAttribute("role","group"); controls.setAttribute("aria-label","额度曲线时间范围");
    for (const hours of quotaHours) {
      const button = element("button","",hours + "h");
      button.title = "近 " + hours + " 小时";
      button.setAttribute("aria-label",button.title);
      button.type = "button"; button.dataset.hours = hours; button.dataset.focus = "hours-" + hours;
      button.setAttribute("aria-pressed",String(state.hours === hours));
      button.addEventListener("click",() => {
        if (hours === state.hours) return;
        state.hours = hours; state.ts = null;
        drawQuotaHistory(panel,q,cutoff,state);
        panel.querySelector('[data-hours="' + hours + '"]').focus({preventScroll:true});
        resize(); scheduleSave();
      });
      controls.append(button);
    }
    const heading = element("div","quota-trend-head");
    heading.append(element("strong","",q.name + " · 消耗分析"),controls);
    panel.replaceChildren(heading);
    if (!points.length) {
      panel.append(element("p","quota-note","近 " + state.hours + " 小时没有额度记录。"));
      drawForecast(panel,q);
      return;
    }
    const yMin = percent ? 0 : Math.min(0,...points.map(p => p.value));
    const yMax = percent ? 100 : Math.max(yMin+1,...points.map(p => p.value));
    const x = p => 2 + 296 * (p.ts-start) / (cutoff-start);
    const y = p => 3 + 50 * (1-(p.value-yMin)/(yMax-yMin));
    const chart = element("div","quota-chart");
    const scale = element("div","quota-scale"); scale.setAttribute("aria-hidden","true");
    for (const n of [yMax,yMin]) {
      const label = element("span","",quotaNumber.format(n) + (percent ? "%" : "")); label.title = balance(n); scale.append(label);
    }
    const plot = element("div","quota-plot");
    plot.tabIndex = 0; plot.dataset.focus = "plot"; plot.setAttribute("role","slider");
    plot.setAttribute("aria-label",q.name + " 额度观测点"); plot.setAttribute("aria-valuemin","1"); plot.setAttribute("aria-valuemax",points.length);
    const svg = trendSvg("svg",{viewBox:"0 0 300 56",preserveAspectRatio:"none","aria-hidden":"true"});
    const drops = [];
    const highlight = trendSvg("rect",{class:"quota-highlight",y:0,height:56});
    svg.append(highlight);
    for (const run of segments) {
      svg.append(trendSvg("polyline",{class:"quota-segment",points:run.map(p => x(p).toFixed(2)+","+y(p).toFixed(2)).join(" ")}));
      for (let i = 1; i < run.length; i++) {
        if (run[i].drop_range) drops.push({from:run[i-1],to:run[i]});
      }
    }
    svg.append(trendSvg("path",{class:"quota-dots",d:points.map(p => "M"+x(p).toFixed(2)+" "+y(p).toFixed(2)+"h.01").join(" ")}));
    const cursor = trendSvg("line",{class:"quota-guide",y1:0,y2:56});
    const marker = trendSvg("circle",{class:"quota-marker",r:2.6});
    svg.append(cursor,marker); plot.append(svg);
    const axis = element("div","quota-axis"); axis.setAttribute("aria-hidden","true");
    const endpoint = state.hours === 24 ? stamp : when;
    axis.append(element("span","",endpoint(start)),element("span","",when((start+cutoff)/2)),element("span","",endpoint(cutoff)));
    chart.append(scale,plot,axis);
    const reading = element("p","quota-reading");
    if (breaks.size) {
      const note = "折线断开处表示" + [...breaks].join("、");
      plot.title = note;
      plot.setAttribute("aria-description",note);
    }
    panel.append(chart,reading);

    const nearest = ts => {
      let lo = 0, hi = points.length-1;
      while (lo < hi) {
        const mid = Math.floor((lo+hi)/2);
        if (points[mid].ts < ts) lo = mid+1; else hi = mid;
      }
      return lo && ts-points[lo-1].ts < points[lo].ts-ts ? lo-1 : lo;
    };
    let current = -1;
    function select(index, remember) {
      const p = points[index];
      if (remember) state.ts = p.ts;
      if (index === current) return;
      current = index;
      const date = new Date(p.ts*1000);
      const text = stamp(p.ts) + ":" + String(date.getSeconds()).padStart(2,"0") + " 观测 · 剩余 " + balance(p.value);
      reading.textContent = text;
      plot.setAttribute("aria-valuenow",index+1); plot.setAttribute("aria-valuetext",text);
      cursor.setAttribute("x1",x(p)); cursor.setAttribute("x2",x(p)); marker.setAttribute("cx",x(p)); marker.setAttribute("cy",y(p));
    }
    function pointedTime(event) {
      const bounds = plot.getBoundingClientRect();
      const fraction = ((event.clientX-bounds.left)/bounds.width*300-2)/296;
      return start + fraction*(cutoff-start);
    }
    const inspect = event => select(nearest(pointedTime(event)),false);
    plot.addEventListener("pointermove",inspect); plot.addEventListener("pointerdown",inspect);
    plot.addEventListener("keydown",event => {
      const next = {ArrowLeft:current-1,ArrowDown:current-1,ArrowRight:current+1,ArrowUp:current+1,Home:0,End:points.length-1}[event.key];
      if (next == null) return;
      event.preventDefault(); select(Math.min(points.length-1,Math.max(0,next)),true);
    });
    select(state.ts == null ? points.length-1 : nearest(state.ts),false);
    if (drops.length) {
      const actions = element("div","quota-drops");
      const link = element("button","quota-link","查看同期会话");
      link.type = "button"; link.dataset.focus = "sessions";
      const selection = element("span","quota-drop");
      selection.setAttribute("aria-live","polite");
      const arrows = [-1,1].map(step => {
        const button = element("button","quota-step",step < 0 ? "‹" : "›");
        button.type = "button"; button.dataset.focus = "step" + step;
        button.title = step < 0 ? "上一段下降" : "下一段下降";
        button.setAttribute("aria-label",button.title);
        button.addEventListener("click",() => { mark(active + step,true); scheduleSave(); });
        return button;
      });
      if (drops.length > 1) actions.append(arrows[0],selection,arrows[1]);
      else actions.append(selection);
      actions.append(link);
      panel.append(actions);
      let active;
      function mark(index, remember) {
        active = index;
        const {from,to} = drops[index];
        const begin = x(from), width = Math.max(3,x(to)-begin);
        highlight.setAttribute("x",Math.min(300-width,begin));
        highlight.setAttribute("width",width);
        const delta = quotaNumber.format(from.value-to.value) + (percent ? " 个百分点" : unit ? " " + unit : "");
        selection.textContent = when(from.ts) + "–" + when(to.ts) + "  ↓ " + delta;
        link.title = stamp(from.ts) + " 至 " + stamp(to.ts) + " 的本机活动，不能直接归因于账号扣额";
        arrows[0].disabled = !active;
        arrows[1].disabled = active === drops.length-1;
        if (remember) select(nearest(to.ts),true);
      }
      function openDrop(index) {
        mark(index,true);
        const [start,end] = drops[index].to.drop_range;
        monitor.openCustomRange(q.provider, {start, end});
        switchView("monitor");
        scheduleSave();
      }
      const saved = drops.findIndex(d => d.to.ts === state.ts);
      mark(saved < 0 ? drops.length-1 : saved,false);
      plot.title = [plot.title,"点按下降区间查看同期会话，或用方向键选择观测点后按回车"].filter(Boolean).join("。");
      plot.setAttribute("aria-keyshortcuts","Enter");
      plot.addEventListener("click",event => {
        const time = pointedTime(event);
        const index = drops.findIndex(d => d.from.ts <= time && d.to.ts >= time);
        if (index >= 0) openDrop(index);
      });
      plot.addEventListener("keydown",event => {
        const index = drops.findIndex(d => d.to === points[current]);
        if (index < 0) return;
        if (event.key === "Enter") { event.preventDefault(); openDrop(index); }
        else if (event.key.startsWith("Arrow") || ["Home","End"].includes(event.key)) mark(index,true);
      });
      link.addEventListener("click",() => openDrop(active));
    }
    drawForecast(panel,q);
  }
  function quotaWindow(q, cutoff) {
    const row = element("details", "quota-window");
    const key = JSON.stringify([q.provider,q.id]);
    const state = quotaTrends.get(key) || {open:false,hours:quotaHours[0],ts:null};
    row.dataset.key = key; row.dataset.quotaId = q.id; row.dataset.provider = q.provider;
    row.dataset.windowKey = q.window_key || "";
    const trigger = element("summary","quota-trigger"); trigger.dataset.focus = "trigger";
    trigger.title = "查看" + q.name + "的消耗分析";
    const line = element("div", "window-line");
    const label = element("span", "window-name", q.period);
    label.title = q.label || "";
    const pct = q.remaining_percent;
    const amount = Number.isFinite(q.remaining_amount) ? number.format(q.remaining_amount) + (q.unit ? " " + q.unit : "") : "";
    const value = element("strong", "window-value", Number.isFinite(pct) ? number.format(pct) : amount || "—");
    if (Number.isFinite(pct)) value.append(element("small","","%"));
    line.append(value);
    const context = names[q.provider] + (q.group ? " · " + q.group : "");
    trigger.append(element("span","sr-only",context + " · "),label,line);
    if (Number.isFinite(pct)) {
      row.dataset.percent = pct;
      line.append(element("span","quota-low","额度偏低"));
      updateLowQuota(row);
      const track = element("div", "track");
      track.setAttribute("aria-hidden","true");
      const bar = element("i");
      bar.style.width = Math.max(0, Math.min(100,pct)) + "%";
      track.append(bar); trigger.append(track);
    }
    const note = element("p","quota-meta");
    if (Number.isFinite(pct) && amount) note.append(element("span","","剩余 " + amount));
    if (Number.isFinite(q.reset_at)) {
      note.append(element("span","",stamp(q.reset_at) + " 重置"));
      note.append(countdown(q.reset_at,cutoff));
      note.title = "重置 " + new Date(q.reset_at*1000).toLocaleString("zh-CN");
    } else note.append("重置时间未提供");
    trigger.append(note);
    const panel = element("div","quota-history");
    row.append(trigger,panel); row.open = state.open;
    if (state.open) drawQuotaHistory(panel,q,cutoff,state);
    row.addEventListener("toggle",() => {
      if (!row.isConnected || state.open === row.open) return;
      state.open = row.open;
      if (row.open) {
        quotaTrends.set(key,state);
        if (!panel.childElementCount) drawQuotaHistory(panel,q,cutoff,state);
        panel.scrollIntoView({block:"nearest"});
      } else if (state.hours === quotaHours[0]) quotaTrends.delete(key);
      resize(); scheduleSave();
    });
    return row;
  }
  function resetCreditTime(ts, cutoff) {
    if (ts === null) return "无到期日";
    const seconds = ts - cutoff;
    if (seconds <= 0) return "已到期";
    if (seconds < 60) return "剩余不足 1 分钟";
    const days = Math.floor(seconds / 86400);
    const hours = Math.floor(seconds / 3600) % 24;
    const minutes = Math.floor(seconds / 60) % 60;
    const parts = [days && days + " 天", seconds >= 3600 && hours + " 小时", minutes + " 分钟"];
    return "剩余 " + parts.filter(Boolean).join(" ");
  }
  // Keep native controls across quota redraws, even when their state arrives first.
  function settingsShortcut(id, label, action) {
    const button = element("button","quota-shortcut",label);
    button.id = id;
    button.type = "button";
    button.hidden = true;
    button.title = "在设置中查看并安装 " + label;
    button.addEventListener("click", () => send(action));
    return button;
  }
  const showSkill = settingsShortcut("show-skill","CUskill","showSkill");
  const showStyle = settingsShortcut("show-style","沟通风格","showStyle");

  // A one-use confirmation stays in memory only.
  const resetUse = element("button","reset-use","使用");
  const resetAction = element("div","reset-action");
  let resetKey = "", resetRequest, resetToken, resetExpiry, firstCreditExpiry;
  resetUse.type = "button";
  resetUse.title = "核对当前额度，确认后使用 1 张重置卡";
  resetUse.setAttribute("aria-label","使用 Codex 重置卡");
  resetUse.setAttribute("aria-controls","reset-action");
  resetUse.setAttribute("aria-expanded","false");
  resetAction.id = "reset-action";
  resetAction.setAttribute("aria-live","polite");
  resetAction.hidden = resetUse.hidden = true;
  resetUse.addEventListener("click",() => requestReset(false));
  window.addEventListener("antidex-native",({detail}) => {
    if (!native) return;
    showSkill.hidden = detail?.skill?.status !== "missing";
    showStyle.hidden = detail?.style?.status !== "missing";
    const release = $("app-release");
    const {available, latest, autoInstall, installing, ready, installError} = detail?.update || {};
    release.hidden = !available && !installing && !ready;
    if (!release.hidden) {
      const fallback = installError || typeof autoInstall !== "boolean";
      release.disabled = !!(installing || ready);
      release.dataset.action = fallback ? "openRelease" : "installUpdate";
      release.title = installError || "";
      release.firstElementChild.textContent = "Antidex " + latest +
        (ready ? " 已就绪" : installing ? "" : installError ? " 更新失败" : " 可用");
      release.lastElementChild.textContent = ready ? "收起面板并关闭所有窗口后自动重启" :
        installing ? "正在下载并验证更新…" : fallback ? "去 GitHub 下载 ↗" : "安装更新";
    }
    const setup = $("setup-notice");
    const notice = detail?.setup_notice || "";
    setup.hidden = !notice;
    setup.title = notice;
    setup.setAttribute("aria-label", notice ? "检查环境，" + notice : "检查环境");
    const key = typeof detail?.reset_key === "string" ? detail.reset_key : "";
    if (resetKey !== key) cancelResetPreview();
    resetKey = key;
    resetUse.hidden = !resetKey;
    resize();
  });
  function showResetAction(message, windows = [], token = null) {
    clearTimeout(resetExpiry);
    resetToken = token;
    resetUse.disabled = Boolean(message);
    resetUse.setAttribute("aria-expanded", String(Boolean(message)));
    resetAction.hidden = !message;
    resetAction.replaceChildren();
    if (!message) return resize();
    if (windows.length) {
      const limits = windows.map(({minutes,remaining}) => {
        const name = minutes % 1440 === 0 ? minutes/1440 + " 天"
          : minutes % 60 === 0 ? minutes/60 + " 小时" : minutes + " 分钟";
        return name + "额度剩余 " + quotaNumber.format(remaining) + "%";
      });
      resetAction.append(element("strong","",limits.join(" · ")));
    }
    resetAction.append(element("p","",message));
    if (!resetRequest?.confirming) {
      const cancel = element("button","reset-cancel",token || resetRequest ? "取消" : "关闭");
      cancel.type = "button";
      cancel.addEventListener("click",() => {
        resetRequest = null;
        showResetAction("");
        resetUse.focus({preventScroll:true});
      });
      resetAction.append(cancel);
    }
    if (token) {
      const confirm = element("button","reset-confirm","确认使用");
      confirm.type = "button";
      confirm.addEventListener("click",() => {
        if (confirm.isConnected && token === resetToken) requestReset(true);
      }, {once:true});
      resetAction.append(confirm);
      resetExpiry = setTimeout(() => showResetAction("确认已过期，请重新核对额度。"),60000);
    }
    if (panelVisible && view === "quotas") resetAction.scrollIntoView({block:"nearest"});
    resize();
  }
  function cancelResetPreview() {
    if (resetToken || resetRequest?.confirming === false) {
      resetRequest = null;
      showResetAction("");
    }
  }
  async function requestReset(confirming) {
    if (!resetKey || resetRequest || !panelVisible || document.hidden || view !== "quotas") return;
    if (confirming ? !resetToken : resetUse.disabled || !resetUse.isConnected) return;
    const body = confirming ? {token:resetToken} : {};
    const request = resetRequest = {confirming};
    showResetAction(confirming ? "正在重置 Codex 额度…" : "正在核对当前额度和重置卡…");
    const failed = confirming ? "重置结果未知，请先在 Codex 核对用量和重置记录，避免重复使用。"
      : "暂时无法核对额度，未使用重置卡。";
    try {
      const res = await fetch("/api/quotas/reset/" + (confirming ? "confirm" : "preview"), {
        method:"POST", redirect:"error", signal:AbortSignal.timeout(45000), body:JSON.stringify(body),
        headers:{"Content-Type":"application/json","X-Antidex-Request":"1","X-Antidex-Reset":resetKey}
      });
      const data = await res.json();
      if (request !== resetRequest) return;
      resetRequest = null;
      if (!res.ok) showResetAction(data.error || failed);
      else if (!confirming && data.outcome === "ready" && data.token) {
        if (data.expires_at !== firstCreditExpiry) {
          showResetAction("第一张重置卡已变化，请点「同步」后重新核对。");
        } else {
          const target = data.available_count > 1 ? "将使用第 1 张重置卡" : "将使用 1 张重置卡";
          showResetAction(target + "，额度刷新时间可能改变。", data.windows, data.token);
        }
      } else {
        const messages = {
          reset:data.refreshed ? "已使用 1 张重置卡，Codex 额度已重置。" : "已使用 1 张重置卡，最新额度暂未同步。",
          nothingToReset:"当前无需重置。至少一项适用额度剩余低于 80% 时可使用。",
          noCredit:"当前没有可用的重置卡。",
          alreadyRedeemed:"这张重置卡已使用，请核对最新额度。",
          unavailable:"未能核实当前额度或重置卡，本次未使用。",
          changed:"账号或重置卡已变化，本次未使用，请重新核对。",
          unknown:failed
        };
        showResetAction(messages[data.outcome] || failed, data.windows);
      }
    } catch {
      if (request !== resetRequest) return;
      resetRequest = null;
      showResetAction(failed);
    }
    if (confirming) send("refreshMenu");
    if (panelVisible && view === "quotas") {
      stopQuotaRequest();
      await readQuotas();
    }
  }
  function resetCreditList(credits) {
    const list = element("div","reset-list");
    const count = credits.available_count;
    const known = Number.isInteger(count) && count >= 0;
    if (credits.state === "pending") list.title = "正在查询重置卡…";
    if (credits.state === "error") list.title = "重置卡读取失败，点击底部「同步」重试。";
    if (!known || count === 0) {
      const row = element("p","reset-credits");
      row.append(element("strong","",known ? "重置卡 0 张" : "重置卡"));
      if (!known) {
        const hint = credits.state === "idle" ? "点「同步」查看" :
          credits.state === "pending" ? "查询中…" : "暂时无法读取";
        row.append(element("span","",hint));
      }
      list.append(row,resetAction);
      return list;
    }
    for (let i = 0; i < count; i++) {
      const row = element("p","reset-credits");
      const name = count === 1 ? "重置卡 1 张" : "重置卡 " + (i+1) + " / " + count;
      row.append(element("strong","",name),element("span","reset-remaining"));
      list.append(row);
      if (i === 0) list.append(resetAction);
    }
    return list;
  }
  function updateResetCredits(credits, cutoff) {
    // The collector sorts the same way for display and redemption, with undated cards last.
    const dates = credits?.expires_at || [];
    const rows = $("quota-groups").querySelectorAll(".reset-remaining");
    rows.forEach((span, i) => {
      const label = i < dates.length ? resetCreditTime(dates[i], cutoff) : "剩余时间未提供";
      if (span.textContent !== label) span.textContent = label;
    });
    const first = dates[0];
    const usable = credits?.state === "ok" && rows.length && dates.length === rows.length &&
      (first === null || first > cutoff);
    if (!usable || first !== firstCreditExpiry) cancelResetPreview();
    firstCreditExpiry = usable ? first : undefined;
    if (!usable) resetUse.remove();
    else if (resetUse.parentNode !== rows[0].parentNode) rows[0].after(resetUse);
  }
  // Advance local countdowns at their own minute boundaries, independently of log scans.
  let countdownTimer;
  function updateCountdowns(credits, cutoff) {
    clearTimeout(countdownTimer);
    updateResetCredits(credits, cutoff);
    const deadlines = (credits?.expires_at || []).filter(ts => ts > cutoff);
    for (const span of $("quota-groups").querySelectorAll(".quota-countdown")) {
      const ts = Number(span.dataset.resetAt);
      const text = ts > cutoff ? "剩余 " + remainingTime(ts - cutoff) : "已到重置时间";
      if (span.textContent !== text) span.textContent = text;
      if (ts > cutoff) deadlines.push(ts);
    }
    if (!deadlines.length || !panelVisible || document.hidden) return;
    const delay = Math.min(...deadlines.map(ts => (ts - cutoff) % 60));
    const start = Date.now();
    countdownTimer = setTimeout(() => {
      if (!panelVisible || document.hidden || view !== "quotas") return;
      const now = cutoff + (Date.now() - start) / 1000;
      updateCountdowns(credits, now);
      if (deadlines.some(ts => ts <= now)) readQuotas();
    }, delay * 1000 + 10);
  }
  function quotaCard(provider, snapshots, source, cutoff, credits) {
    const card = element("section","quota-card");
    card.dataset.provider = provider;
    const head = element("div","quota-head");
    const icon = element("img");
    icon.src = "/" + provider + ".svg"; icon.alt = ""; icon.width = icon.height = 23;
    const heading = element("h2","",names[provider]);
    const state = element("span","source-state", states[source?.state] || "待更新");
    state.dataset.state = source?.state || "";
    state.title = source?.detail || "";
    head.append(icon,heading);
    if (provider === "codex") head.append(showStyle);
    if (provider === "antigravity") head.append(showSkill);
    head.append(state);
    card.append(head);

    const fresh = snapshots.map(quotaLabels).sort((a,b) =>
      a.group.localeCompare(b.group,"zh-CN") || (a.window_minutes ?? Infinity)-(b.window_minutes ?? Infinity) || String(a.id).localeCompare(String(b.id)));
    let pair;
    for (const [index,q] of fresh.entries()) {
      if (q.group !== fresh[index-1]?.group) {
        if (q.group) card.append(element("h4","quota-group-name",q.group));
        pair = null;
      }
      if (!pair || pair.childElementCount === 2) {
        pair = element("div","quota-pair");
        card.append(pair);
      }
      pair.append(quotaWindow(q,cutoff));
    }
    if (!fresh.length) {
      const text = "暂无有效额度记录。" + (source?.state === "ok" ? "" : source?.detail || "");
      card.append(element("p","quota-note",text));
    }
    if (provider === "codex" && credits) card.append(resetCreditList(credits));
    return card;
  }
  const reload = $("reload"), syncLabel = reload.querySelector(".sync-label");
  let syncPhase = "idle", syncTimer;
  let syncError = "", syncErrorTimer;

  function syncControls() {
    reload.disabled = syncPhase !== "idle";
    syncLabel.textContent = reload.disabled ? "同步中…" : "同步";
  }

  function showSyncError(message) {
    syncError = message;
    clearTimeout(syncErrorTimer);
    syncErrorTimer = setTimeout(() => {
      syncError = "";
      statusBar(); resize();
    }, 6000);
  }

  function syncStatus({sync, sources, reset_credits:credits}) {
    if (sync?.pending?.length) syncPhase = "waiting";
    if (sync?.pending?.length || credits?.state === "pending") {
      if (panelVisible && !document.hidden) syncTimer = setTimeout(refresh,600);
      return;
    }
    if (syncPhase !== "waiting") return;
    syncPhase = "idle";
    send("refreshMenu");
    const failed = Object.keys(names).filter(id =>
      sources[id]?.state !== "paused" && sync?.sources?.[id]?.state === "error").map(id => names[id]);
    if (credits?.state === "error" && sources.codex?.state !== "paused") failed.push("重置卡");
    if (failed.length) showSyncError(failed.join("、") + " 同步失败，请重试。");
    if (view === "monitor") {
      syncPhase = "refreshing";
      monitor.refresh(true).finally(() => {
        syncPhase = "idle";
        syncControls();
      });
    }
  }

  async function syncPanel() {
    if (syncPhase !== "idle") return;
    stopQuotaRequest();
    syncPhase = "posting";
    clearTimeout(syncErrorTimer);
    syncError = "";
    statusBar();
    resize();
    try {
      const res = await fetch("/api/quotas/sync", {method:"POST", signal:AbortSignal.timeout(10000), headers:{
        "Content-Type":"application/json", "X-Antidex-Request":"1"}, body:"{}"});
      if (!res.ok) throw Error();
      syncPhase = "waiting";
    } catch {
      syncPhase = "idle";
      showSyncError("未能发起同步，已保留上次记录。请重试。");
      statusBar(); resize();
    }
    return refresh();
  }
  async function readQuotas() {
    if (quotaRequest || syncPhase === "posting" || (view !== "quotas" && syncPhase !== "waiting")) return;
    clearTimeout(syncTimer);
    const request = new AbortController();
    quotaRequest = request;
    try {
      const res = await fetch("/api/quotas", {cache:"no-store", signal:request.signal});
      if (!res.ok) throw Error();
      const data = await res.json();
      if (request.signal.aborted) return;
      if (view === "quotas") renderQuotas(data);
      syncStatus(data);
      if (view === "quotas") panelUpdated(data.panel_updated_at, data.generated_at);
      errors.quotas = "";
    } catch {
      if (request.signal.aborted) return;
      if (syncPhase === "waiting") {
        syncPhase = "idle";
        showSyncError("未能读取同步结果，请重试。");
      }
      errors.quotas = "额度读取失败，" + (quotaStamp ? "当前显示上次记录。" : "请检查本机采集服务。");
    } finally {
      if (quotaRequest === request) {
        quotaRequest = null;
        statusBar(); resize();
      }
    }
  }
  function renderQuotas(data) {
    const cutoff = data.generated_at;
    const current = data.quotas.filter(q => !isExpired(q,cutoff));
    const signature = JSON.stringify([current,data.sources,data.reset_credits,Math.floor(cutoff/60)]);
    if (quotaStamp !== signature) {
      const groups = $("quota-groups"), active = document.activeElement;
      const focusedRow = active.matches(":focus-visible") && active.closest(".quota-window");
      const scroll = $("content").scrollTop;
      const cards = Object.keys(names).map(p => quotaCard(p,current.filter(q=>q.provider===p),
        data.sources[p],cutoff,data.reset_credits));
      groups.replaceChildren(...cards);
      if (active === showSkill || active === showStyle || resetAction.contains(active)) active.focus({preventScroll:true});
      else if (focusedRow) {
        const row = [...groups.querySelectorAll(".quota-window")].find(el => el.dataset.key === focusedRow.dataset.key);
        const target = row?.querySelector('[data-focus="' + active.dataset.focus + '"]') || row?.querySelector("summary");
        target?.focus({preventScroll:true});
      }
      $("content").scrollTop = scroll;
      quotaStamp = signature;
    }
    if (restoringQuotas) {
      $("content").scrollTop = savedQuotaScroll;
      restoringQuotas = false;
    }
    updateCountdowns(data.reset_credits, cutoff);
  }
  function stopQuotaRequest() {
    clearTimeout(countdownTimer);
    clearTimeout(syncTimer);
    quotaRequest?.abort();
    quotaRequest = null;
  }
  function refresh() {
    if (!panelVisible || document.hidden) return;
    if (view === "quotas" || syncPhase === "waiting") return readQuotas();
    return monitor.refresh();
  }
  function schedule() {
    clearTimeout(timer);
    if (!panelVisible || document.hidden) return;
    timer = setTimeout(async () => {
      try { await refresh(); } finally { schedule(); }
    }, interval*1000);
  }
  function switchView(next) {
    if (next === view) return;
    if (view === "quotas") {
      cancelResetPreview(); savedQuotaScroll = quotaPosition();
      if (syncPhase === "waiting") clearTimeout(countdownTimer);
      else stopQuotaRequest();
    } else if (view === "monitor") monitor.hide();
    view = next;
    for (const button of document.querySelectorAll("[data-view]")) button.setAttribute("aria-pressed",String(button.dataset.view===next));
    $("quotas-view").hidden = next !== "quotas";
    $("monitor-view").hidden = next !== "monitor";
    statusBar();
    let loading;
    if (next === "monitor") {
      loading = monitor.show(defaultPeriod, {preload: !panelVisible});
    } else {
      restoringQuotas = !quotaStamp;
      $("content").scrollTop = savedQuotaScroll;
      if (panelVisible || !quotaStamp) loading = readQuotas();
    }
    resize();
    return loading;
  }
  function resetToDefaults() {
    monitor.resetSession();
    quotaTrends.clear();
    for (const group of $("quota-groups").querySelectorAll("details[open]")) group.open = false;
    savedQuotaScroll = 0;
    switchView("quotas");
    $("content").scrollTop = 0;
  }
  function setPanelVisible(visible) {
    if (panelVisible === visible) return;
    if (!visible) {
      cancelResetPreview();
      const saving = finishPanelState();
      panelVisible = false;
      clearTimeout(timer);
      if (view === "monitor") monitor.hide();
      else if ($("quotas-view").contains(document.activeElement)) document.activeElement.blur();
      stopQuotaRequest();
      if (view && !rememberPosition) resetToDefaults();
      return saving;
    }
    panelVisible = true;
    closing = false;
    return ready.then(() => {
      if (!panelVisible) return;
      lastHeight = null;
      readPreferences().then(schedule);
      if (view === "monitor") monitor.show(defaultPeriod);
      if (view === "quotas" || syncPhase === "waiting") readQuotas();
      resize(); schedule();
    });
  }

  document.documentElement.classList.toggle("native",Boolean(native));
  monitor.init({
    scrollRoot:$("content"), onResize:resize, onStateChange:scheduleSave,
    onUpdate(ts, generatedAt) { panelUpdated(ts, generatedAt); errors.monitor = ""; if (view === "monitor") statusBar(); },
    onError(message) { errors.monitor = message; if (view === "monitor") { statusBar(); resize(); } }
  });
  for (const button of document.querySelectorAll("[data-view]")) button.addEventListener("click",async () => {
    await ready;
    switchView(button.dataset.view);
    scheduleSave();
  });
  window.addEventListener("antidex-command",async ({detail}) => {
    if (!["quotas","monitor","sync"].includes(detail)) return;
    await ready;
    if (!panelVisible) return;
    switchView(detail === "sync" ? "quotas" : detail);
    scheduleSave();
    if (detail === "sync") syncPanel();
  });
  $("content").addEventListener("scroll", scheduleSave, {passive:true});
  window.flushPanelState = finishPanelState;
  window.setPanelVisible = setPanelVisible;
  window.panelSettingsChanged = async prefs => {
    preferencesRevision++;
    await ready;
    applyPreferences(prefs);
    if (panelVisible) { refresh(); schedule(); }
  };
  window.addEventListener("pagehide", finishPanelState);
  window.addEventListener("pageshow", event => { if (event.persisted) location.reload(); });
  $("open-settings").addEventListener("click",async () => {
    if (native) send("settings");
    else { await flushPanelState(); location.assign("/settings"); }
  });
  $("dismiss").addEventListener("click",()=>send("close"));
  $("app-release").addEventListener("click",event => send(event.currentTarget.dataset.action));
  $("setup-notice").addEventListener("click",()=>send("showSetup"));
  $("quit").addEventListener("click",()=>send("quit"));
  reload.addEventListener("click",syncPanel);
  media.addEventListener("change",applyTheme);
  window.addEventListener("focus",()=>{ if (panelVisible) readPreferences().then(schedule); });
  document.addEventListener("visibilitychange",()=>{ if (document.hidden) cancelResetPreview(); else refresh(); schedule(); });
  applyTheme();
  const ready = Promise.all([readPreferences(), readPanelState()]).then(([, lastView]) => {
    const loading = switchView(lastView === "monitor" ? "monitor" : "quotas");
    // Prepare the first frame once, then leave the hidden view idle until the menu opens.
    if (!panelVisible && view === "monitor") Promise.resolve(loading).then(() => {
      if (!panelVisible && view === "monitor") monitor.hide();
    });
    schedule();
  });
})();
