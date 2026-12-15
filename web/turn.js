"use strict";

(() => {
  const {providers, time, dateTime, count, yuan, stamp, node, coverage, turnLabel} = window.meterFormat;
  const $ = id => document.getElementById(id);
  const outputKinds = {message:"有文字回复", tool_call:"仅调用工具", compaction:"上下文压缩"};
  const native = window.webkit?.messageHandlers?.antidex;
  const dark = matchMedia("(prefers-color-scheme: dark)");
  const inspector = window.createCallDetail((row, signal, part) =>
    read(part ? "call-part" : "call-detail", row, signal, part));
  const tabs = [$("overview-tab"), $("calls-tab")];
  let selected, key, request, events = [], current = -1, theme = "system";

  function applyTheme() {
    document.documentElement.dataset.theme = theme === "system" ? (dark.matches ? "dark" : "light") : theme;
  }
  applyTheme();
  dark.addEventListener("change", applyTheme);
  async function preferences() {
    try {
      theme = (await (await fetch("/api/settings")).json()).theme || "system";
      applyTheme();
    } catch { /* Keep the current appearance if the collector is restarting. */ }
  }
  window.addEventListener("focus", preferences);
  preferences();

  function selectTab(tab, previousCall) {
    for (const button of tabs) {
      const active = button === tab;
      button.tabIndex = active ? 0 : -1;
      button.setAttribute("aria-selected", String(active));
      $(button.getAttribute("aria-controls")).hidden = !active || !events.length;
    }
    if (tab === tabs[1] && events.length && current < 0) {
      const index = previousCall ? events.findIndex(row => row.id === previousCall) : -1;
      selectCall(Math.max(0, index), index < 0);
    }
  }
  for (const tab of tabs) {
    tab.addEventListener("click", () => selectTab(tab));
    tab.addEventListener("keydown", event => {
      if (!["ArrowRight", "ArrowLeft", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      const next = event.key === "Home" ? tabs[0] : event.key === "End" ? tabs[1] : tabs[Number(tab === tabs[0])];
      next.focus(); selectTab(next);
    });
  }

  async function read(endpoint, {provider, id}, signal, part) {
    const headers = {"Content-Type":"application/json", "X-Antidex-Request":"1"};
    if (endpoint !== "turn") {
      if (!key) return {error:"请从 Antidex 菜单栏查看本机对话原文。"};
      headers["X-Antidex-Detail"] = key;
    }
    const response = await fetch("/api/" + endpoint, {
      method:"POST", cache:"no-store", signal, headers, body:JSON.stringify({provider, id, ...part})
    });
    const result = await response.json();
    if (!response.ok) return {error:result.error || "读取失败", retry:response.status >= 500};
    return result;
  }

  function renderSummary(data) {
    const first = events[0], last = events[events.length - 1];
    const label = turnLabel({turn_id:first.turn_id, turn_number:data.turn_number, calls:events.length});
    const models = [...new Set(events.map(e => e.model).filter(Boolean))].join(" · ");
    const date = stamp(first.ts, dateTime);
    const end = stamp(last.ts, dateTime);
    const range = date === end ? date : date + " – " + (end.slice(0,10) === date.slice(0,10) ? stamp(last.ts, time) : end);
    $("turn-title").title = $("turn-title").textContent = data.session_name || models || providers[first.provider];
    $("turn-stamp").textContent = [providers[first.provider], label, range].join(" · ");
    $("turn-count").textContent = count(events.length);
    const scope = $("turn-scope");
    scope.hidden = !(selected.matched > 0 && selected.matched < events.length);
    if (!scope.hidden) scope.textContent = "列表匹配 " + count(selected.matched) + " 次调用，详情包含整轮 " + count(events.length) + " 次调用。";

    const sum = field => {
      const values = events.map(row => row[field]).filter(Number.isFinite);
      return values.length ? values.reduce((a,b) => a + b, 0) : null;
    };
    const input = sum("input_tokens"), cached = sum("cached_tokens");
    const stats = [
      ["Token 总量", count(sum("total_tokens"))],
      ["输入（含缓存）", count(input)],
      ["缓存读取", count(cached)],
      ["输出", count(sum("output_tokens"))],
      ["API 等价估算", yuan(sum("estimated_cny"))]
    ];
    $("turn-metrics").replaceChildren(...stats.map(([label, value]) => {
      const item = node("div");
      item.append(node("dt", "", label), node("dd", "", value));
      return item;
    }));
    const notes = coverage({calls:events.length, token_calls:events.filter(e => Number.isFinite(e.total_tokens)).length,
      priced_calls:events.filter(e => Number.isFinite(e.estimated_cny)).length});
    const partial = ["input_tokens", "cached_tokens", "output_tokens"].some(k =>
      events.some(e => e[k] == null) && events.some(e => e[k] != null));
    const line = $("turn-coverage");
    line.textContent = [notes, partial ? "分项仅统计有记录的调用" : ""].filter(Boolean).join(" · ");
    line.hidden = !line.textContent;
  }

  function textSection(id, label, text, empty) {
    const section = node("section", "turn-text");
    section.id = id;
    const head = node("div", "call-line"), title = node("h2", "", label);
    head.append(title);
    let content;
    if (!text) content = node("p", "call-note", empty);
    else if (id === "turn-answer") content = window.meterMarkdown.render(text, head);
    else {
      content = node("div", "call-text", text);
      const copy = window.meterMarkdown.copyButton("复制", text, content);
      copy.setAttribute("aria-label", "复制" + label);
      head.append(copy);
    }
    section.append(head, content);
    return section;
  }

  function renderTranscript(data) {
    const host = $("transcript");
    if (data.error) {
      host.replaceChildren(node("p", "call-note", data.error));
      return;
    }
    const input = textSection("turn-input", "我的输入", data.inputs.join("\n\n"),
      data.system ? "这是后台任务，没有直接的用户输入。" : "日志中未找到能与本轮对应的用户输入。");
    const answer = textSection("turn-answer", "模型回答", data.answer,
      data.progress.length ? "已记录过程消息，暂未找到最终回答。" : "本轮暂未记录可见的最终回答。");
    host.replaceChildren(input, answer);
    if (data.progress.length) {
      const progress = node("details", "turn-progress");
      progress.open = !data.answer;
      progress.append(node("summary", "", "过程消息 · " + count(data.progress.length)));
      progress.addEventListener("toggle", () => {
        if (!progress.open || progress.childElementCount > 1) return;
        for (const text of data.progress) progress.append(window.meterMarkdown.render(text));
      });
      host.append(progress);
    }
    if (data.partial) host.append(node("p", "call-note", "仅显示本机日志中可还原的部分内容。"));
  }

  function callButton(row, index) {
    const button = node("button", "turn-call");
    button.dataset.index = index;
    button.setAttribute("aria-pressed", "false");
    const top = node("span", "record-title"), name = node("span", "name", row.model || "模型未记录");
    name.title = name.textContent;
    top.append(name);
    if (Object.hasOwn(outputKinds, row.output_kind)) {
      const tag = node("span", "output-tag", row.output_kind);
      tag.dataset.kind = row.output_kind;
      tag.title = outputKinds[row.output_kind];
      tag.setAttribute("aria-label", tag.title);
      top.append(tag);
    }
    const meta = node("span", "call-line");
    meta.append(node("span", "", stamp(row.ts, time)), node("span", "", count(row.total_tokens) + " Tokens"),
      node("span", "", yuan(row.estimated_cny)));
    button.append(top, meta);
    return button;
  }

  function selectCall(index, resetTab = false) {
    if (!events[index] || current === index) return;
    const list = $("turn-list"), row = list.children[index];
    list.children[current]?.setAttribute("aria-pressed", "false");
    row.setAttribute("aria-pressed", "true");
    row.scrollIntoView({block:"nearest", inline:"nearest"});
    $("call-index").textContent = count(index+1) + " / " + count(events.length);
    inspector.show(events[index], resetTab);
    current = index;
  }
  $("turn-list").addEventListener("click", event => {
    const row = event.target.closest(".turn-call");
    if (row) selectCall(Number(row.dataset.index));
  });
  $("turn-list").addEventListener("keydown", event => {
    const delta = {ArrowUp:-1, ArrowDown:1, ArrowLeft:-1, ArrowRight:1}[event.key];
    if (!delta) return;
    event.preventDefault();
    const i = Number(event.target.dataset.index) + delta;
    selectCall(i);
    $("turn-list").children[i]?.focus({preventScroll:true});
  });

  function clear() {
    request?.abort();
    inspector.clear();
    events = []; current = -1;
    for (const id of ["turn-list","transcript","turn-metrics","turn-stamp","turn-count","turn-scope","call-model","call-stamp"]) {
      $(id).replaceChildren();
    }
    $("turn-scope").hidden = true;
    $("turn-summary").scrollTop = $("turn-list").scrollTop = $("turn-list").scrollLeft = 0;
  }
  async function openTurn(turn, detailKey, refresh = false) {
    const previousCall = refresh && !$("turn-calls").hidden && events[current]?.id;
    clear();
    selected = turn;
    key = detailKey;
    const controller = request = new AbortController();
    const {signal} = controller;
    document.body.dataset.provider = turn.provider;
    $("turn-title").textContent = "对话详情";
    $("turn-status").hidden = false;
    $("turn-status").textContent = "正在读取本轮记录…";
    $("turn-refresh").disabled = false;
    tabs.forEach(tab => { tab.disabled = true; });
    selectTab(tabs[0]);
    try {
      const data = await read("turn", turn, signal);
      if (signal.aborted) return;
      if (!data.events?.length) {
        $("turn-status").textContent = data.error || "未找到本轮记录。";
        return;
      }
      events = data.events;
      renderSummary(data);
      $("turn-list").replaceChildren(...events.map(callButton));
      $("turn-status").hidden = true;
      tabs.forEach(tab => { tab.disabled = false; });
      selectTab(previousCall ? tabs[1] : tabs[0], previousCall);
      $("transcript").replaceChildren(node("p", "call-note", "正在读取本轮原文…"));
      const text = await read("turn-text", turn, signal);
      if (!signal.aborted) renderTranscript(text);
    } catch {
      if (signal.aborted) return;
      if (!events.length) $("turn-status").textContent = "本轮详情读取失败，请刷新重试。";
      else renderTranscript({error:"本轮原文读取失败，请刷新重试。"});
    }
  }
  $("turn-refresh").addEventListener("click", () => openTurn(selected, key, true));
  window.addEventListener("pagehide", () => { clear(); selected = key = null; });
  if (native) {
    window.addEventListener("antidex-native", ({detail}) => {
      if (detail.turn) openTurn(detail.turn, detail.detail_key);
    });
  } else if (window.opener) {
    window.addEventListener("message", event => {
      if (event.source === window.opener && event.origin === location.origin && event.data?.turn) openTurn(event.data.turn);
    });
    window.opener.postMessage("turn-ready", location.origin);
  } else $("turn-status").textContent = "请在调用记录中选择一轮对话。";
})();
