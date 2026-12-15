"use strict";

// The native turn window keeps only the selected call's context in memory.
window.createCallDetail = fetchCall => {
  const {node, count, yuan, tier, share, stamp, time, source} = window.meterFormat;
  const $ = id => document.getElementById(id);
  const dialog = $("call-dialog"), usage = $("call-usage"), context = $("call-context"), answer = $("call-answer");
  const tabs = [...dialog.querySelectorAll('[role="tab"]')];
  const labels = {user:"用户消息", assistant:"历史回答", tool_call:"工具调用", tool_result:"工具结果",
    instructions:"系统与指令", summary:"压缩摘要", file:"文件与附件", skill:"技能", memory:"记忆",
    tool_definition:"工具定义", other:"其他上下文"};
  let request;
  let ordered = false;
  const note = text => node("p", "call-note", text);
  function selectTab(selected) {
    for (const tab of tabs) {
      tab.tabIndex = selected === tab ? 0 : -1;
      tab.setAttribute("aria-selected", String(selected === tab));
      $(tab.getAttribute("aria-controls")).hidden = selected !== tab;
    }
  }
  tabs.forEach((tab, index) => {
    tab.addEventListener("click", () => selectTab(tab));
    tab.addEventListener("keydown", event => {
      const next = {ArrowLeft:index-1, ArrowRight:index+1, Home:0, End:tabs.length-1}[event.key];
      if (next === undefined) return;
      event.preventDefault();
      const target = tabs[(next + tabs.length) % tabs.length];
      target.focus(); selectTab(target);
    });
  });

  function clear() {
    request?.abort();
    request = null;
    for (const panel of [usage, context, answer]) panel.replaceChildren();
  }
  function cacheHitRate({input_tokens: input, cached_tokens: cached}) {
    if (!Number.isFinite(input) || input <= 0 || !Number.isFinite(cached) || cached < 0 || cached > input) return "";
    return share(cached, input);
  }
  function recordDetail(row) {
    const fields = [["总 Tokens", count(row.total_tokens)], ["API 等价估算", yuan(row.estimated_cny)],
      ["输入（含缓存）", count(row.input_tokens)], ["未缓存输入", count(row.uncached_input_tokens)],
      ["缓存读取", count(row.cached_tokens), cacheHitRate(row)], ["缓存写入", count(row.cache_write_tokens)],
      ["输出", count(row.output_tokens)], ["推理", count(row.reasoning_tokens)]];
    const detail = node("div", "call-detail"), dl = node("dl");
    for (const [label, value, rate] of fields) {
      const line = node("div", "data-row"), term = node("dt", "", label);
      if (rate) term.append(node("span", "cache-hit-rate", "命中率 " + rate));
      line.append(term, node("dd", "", value || "—")); dl.append(line);
    }
    detail.append(dl);
    const price = row.breakdown;
    if (price && Number.isFinite(row.usd_cny)) {
      const group = node("div", "fee-breakdown");
      const tierName = tier(price), context = price.context === "全部" ? "" : " · 输入 " + price.context;
      group.append(node("strong", "", "费用构成 · " + tierName + context));
      for (const [key, name] of [["input", "未缓存输入"], ["cached", "缓存读取"], ["output", "输出"]]) {
        const part = price[key], line = node("div", "data-row");
        const unit = Number.isFinite(part.rate) ? " × $" + part.rate + "/百万" : "";
        line.append(node("span", "", name + " " + count(part.tokens) + unit), node("b", "", yuan(part.usd * row.usd_cny)));
        group.append(line);
      }
      const note = node("div", "fee-source");
      note.append(node("span", "", "1 美元 ≈ " + row.usd_cny + " 元"));
      if (price.source?.startsWith("https://")) {
        const link = node("a", "", "官方费率 ↗");
        link.href = price.source; link.rel = "noopener noreferrer"; link.target = "_blank";
        note.append(link);
      }
      group.append(note); detail.append(group);
    }
    if (row.price_reason) detail.append(node("p", "price-reason", row.price_reason));
    const session = node("div", "call-session");
    session.append(node("span", "", "会话 ID"), node("span", "digits", row.session_id || "未记录"));
    detail.append(session);
    return detail;
  }
  function windowUsage(row, capacity) {
    const input = row.input_tokens, cached = row.cached_tokens;
    const info = node("div", "context-window"), heading = node("div", "call-line");
    const known = capacity > 0 && Number.isFinite(input);
    heading.append(node("strong", "", "本次输入"), node("span", "", known ? "占窗口 " + share(input, capacity) : "Token"));
    const amount = node("div", "context-amount", count(input));
    if (capacity > 0) amount.append(node("span", "", " / " + count(capacity) + " Token"));
    info.append(heading, amount);
    if (known) {
      const track = node("div", "context-track"), used = node("div");
      used.style.width = Math.min(100, input * 100 / capacity) + "%";
      track.append(used); info.append(track);
    }
    const stats = node("div", "call-line call-note");
    const rate = cacheHitRate(row);
    stats.append(node("span", "", "缓存读取 " + count(cached) + (rate ? " · " + rate : "")),
      node("span", "", known ? "剩余 " + count(Math.max(0, capacity - input)) : capacity > 0 ? "输入量未记录" : "窗口容量未记录"));
    info.append(stats);
    return info;
  }

  // Split the longest side near half the weight so even small categories stay identifiable.
  function mapTiles(groups, add, x = 0, y = 0, w = 100, h = 100) {
    if (groups.length === 1) return add(groups[0], {left:x+"%", top:y+"%", width:w+"%", height:h+"%"});
    const sum = groups.reduce((n, g) => n + g.chars, 0);
    let split = 1, a = groups[0].chars;
    while (split < groups.length - 1 && 2 * a + groups[split].chars <= sum) a += groups[split++].chars;
    const horizontal = w * 3 > h, dx = horizontal ? w*a/sum : 0, dy = horizontal ? 0 : h*a/sum;
    mapTiles(groups.slice(0, split), add, x, y, dx || w, dy || h);
    mapTiles(groups.slice(split), add, x+dx, y+dy, w-dx, h-dy);
  }

  // An open row owns its text. Closing it releases large results; late replies
  // cannot populate a reopened row or a different selected call.
  function disclosure(summary, readPart, part, item, kind) {
    const row = node("details", "log-entry");
    row.dataset.part = part;
    if (kind) row.dataset.kind = kind;
    row.append(summary);
    row.addEventListener("toggle", () => {
      summary.nextElementSibling?.remove();
      if (!row.open || !row.isConnected) return;
      const body = node("div", "entry-body"), actions = node("div", "call-line");
      row.append(body);
      let text = "";
      async function loadPage(offset) {
        const status = note("正在读取…");
        actions.replaceChildren(status);
        let data;
        try {
          data = await readPart({part, index:item.index, offset});
        } catch {
          data = {error:"无法读取本机日志。", retry:true};
        }
        if (!row.open || !body.isConnected) return;
        if (data.kind && data.kind !== kind) {
          status.textContent = "日志已变化，请刷新本轮记录。";
          return;
        }
        if (data.error) {
          status.textContent = data.error;
          if (data.retry || part === "result") {
            const retry = node("button", "call-action", "重试");
            retry.onclick = () => loadPage(offset);
            actions.append(retry);
          }
          return;
        }
        showText(data);
      }
      function showText(data) {
        text += data.text;
        actions.replaceChildren();
        if (!text) {
          body.replaceChildren(note("日志中这条记录的内容为空。"));
          return;
        }
        const more = data.next_offset != null;
        const markdown = kind === "assistant" && !more;
        const previous = body.querySelector(".call-text");
        const content = markdown ? window.meterMarkdown.render(text, actions) : previous || node("div", "call-text");
        if (!markdown) content.append(data.text);
        if (more) {
          const next = node("button", "call-action", "加载更多");
          next.onclick = () => loadPage(data.next_offset);
          actions.append(next);
        } else {
          if (!markdown) actions.append(window.meterMarkdown.copyButton("复制原文", text, content));
          if (data.truncated) actions.prepend(note("原始日志已截短。"));
        }
        if (content !== previous) body.replaceChildren(content, actions);
      }
      if (item.text && Array.from(item.text).length === item.chars) showText(item);
      else {
        body.append(actions);
        loadPage(0);
      }
      const panel = part === "context" ? context : answer;
      if (!panel.hidden && summary.getBoundingClientRect().bottom + 65 > panel.getBoundingClientRect().bottom)
        summary.scrollIntoView({block:"start"});
    });
    return row;
  }

  function entryList(items, readPart, groupKind) {
    const list = node("div", groupKind ? "context-entries" : "context-order");
    const more = node("button", "load-button");
    const batch = 200;
    let shown = 0;
    function appendBatch(end) {
      const rows = document.createDocumentFragment();
      for (; shown < Math.min(end, items.length); shown++) {
        const item = items[shown], kind = groupKind || item.kind;
        const summary = node("summary"), title = node("span", "entry-title");
        if (!groupKind) title.append(node("span", "entry-kind", labels[kind]));
        if (item.name || groupKind) {
          const name = node("span", "entry-name", item.name || labels[kind]);
          if (item.name) name.title = item.name;
          title.append(name);
        }
        summary.append(node("span", "entry-index", count(item.index + 1)), title);
        if (item.current) summary.append(node("span", "entry-new", "本次新增"));
        summary.append(node("span", "entry-size", count(item.chars) + " 字符"));
        const row = disclosure(summary, readPart, "context", item, kind);
        if (groupKind && shown === 0 && item.text && Array.from(item.text).length === item.chars) row.open = true;
        rows.append(row);
      }
      more.hidden = shown === items.length;
      more.textContent = "继续显示 · 剩余 " + count(items.length - shown) + " 条";
      list.insertBefore(rows, more);
    }
    more.onclick = () => appendBatch(shown + batch);
    if (!groupKind) {
      const head = node("div", "call-line order-heading");
      head.append(note("按本机日志顺序 · 共 " + count(items.length) + " 条"));
      const current = items.findIndex(item => item.current);
      if (current >= 0) {
        const jump = node("button", "jump-current", "定位本次新增 ↓");
        jump.onclick = () => {
          if (shown <= current) appendBatch(current + 20);
          const target = list.querySelector(".entry-new").closest("summary");
          target.focus({preventScroll:true});
          target.scrollIntoView({block:"center"});
        };
        head.append(jump);
      }
      list.append(head);
    }
    list.append(more);
    appendBatch(batch);
    if (!more.hidden) {
      const observer = new IntersectionObserver(([entry]) => {
        if (!entry.isIntersecting) return;
        appendBatch(shown + batch);
        if (more.hidden) observer.disconnect();
      }, {root:context, rootMargin:"0px 0px 300px"});
      observer.observe(more);
      request.signal.addEventListener("abort", () => observer.disconnect(), {once:true});
    }
    return list;
  }

  function contextViews(groups, readPart) {
    const total = groups.reduce((n, g) => n + g.chars, 0);
    const section = node("div", "context-composition"), heading = node("div", "call-line context-heading");
    const title = node("strong"), controls = node("div", "view-switch");
    const byKind = node("button", "", "组成视图"), byOrder = node("button", "", "顺序视图");
    controls.setAttribute("role", "group");
    controls.setAttribute("aria-label", "上下文视图");
    byKind.title = "按日志字符占比查看分类";
    byOrder.title = "按本机日志顺序查看条目";
    controls.append(byKind, byOrder);
    heading.append(title, controls, node("span", "call-note", "共 " + count(total) + " 字符"));
    section.append(heading);
    let chart, sequence;
    function select(inOrder) {
      if (section.isConnected && section.getBoundingClientRect().top < context.getBoundingClientRect().top)
        section.scrollIntoView({block:"start"});
      ordered = inOrder;
      title.textContent = ordered ? "上下文顺序" : "上下文组成";
      byKind.setAttribute("aria-pressed", String(!ordered));
      byOrder.setAttribute("aria-pressed", String(ordered));
      if (ordered && !sequence) {
        const items = [];
        for (const group of groups) for (const item of group.items) items[item.index] = {...item, kind:group.kind};
        section.append(sequence = entryList(items, readPart));
      } else if (!ordered && !chart) {
        section.append(chart = composition(groups, total, readPart));
      }
      if (chart) chart.hidden = ordered;
      if (sequence) sequence.hidden = !ordered;
    }
    byKind.onclick = () => select(false);
    byOrder.onclick = () => select(true);
    select(ordered);
    return section;
  }

  function composition(groups, total, readPart) {
    const chart = node("div", "context-chart"), map = node("div", "context-map");
    const rows = new Map();
    if (total) chart.append(map);
    for (const group of groups) {
      const row = node("details", "context-group"), label = node("summary");
      row.dataset.kind = group.kind;
      const name = node("span", "", labels[group.kind]);
      name.append(node("small", "", count(group.count) + " 条"));
      label.append(name, node("span", "", count(group.chars)), node("b", "", share(group.chars, total) || "—"));
      row.append(label);
      row.addEventListener("toggle", () => {
        if (!row.open || !row.isConnected) return;
        if (!row.querySelector(".context-entries")) row.append(entryList(group.items, readPart, group.kind));
        if (label.getBoundingClientRect().bottom + 65 > context.getBoundingClientRect().bottom)
          label.scrollIntoView({block:"start"});
      });
      chart.append(row);
      rows.set(group.kind, row);
    }
    if (total) mapTiles(groups.filter(g => g.chars > 0), (group, bounds) => {
      const row = rows.get(group.kind), label = row.firstElementChild;
      const tile = node("button", "context-tile");
      tile.type = "button"; tile.tabIndex = -1;
      tile.dataset.kind = group.kind;
      Object.assign(tile.style, bounds);
      const ratio = share(group.chars, total);
      tile.title = labels[group.kind] + " · " + count(group.chars) + " 字符 · " + ratio;
      tile.setAttribute("aria-label", tile.title);
      tile.append(node("span", "", labels[group.kind]), node("b", "", ratio));
      tile.addEventListener("click", () => {
        row.open = !row.open;
        label.focus({preventScroll:true});
        label.scrollIntoView({block:"nearest"});
      });
      for (const target of [tile, label]) {
        target.addEventListener("mouseenter", () => { tile.classList.add("lit"); row.classList.add("lit"); });
        target.addEventListener("mouseleave", () => { tile.classList.remove("lit"); row.classList.remove("lit"); });
      }
      map.append(tile);
    });
    return chart;
  }

  function renderAnswer(data, readPart, preview) {
    const {answer:text, tools, compaction, truncated} = data;
    answer.replaceChildren();
    if (!text) {
      answer.append(note(compaction ? "这次调用用于压缩上下文，没有面向用户的回答。" :
        tools.length ? "这次调用只发出了工具请求，没有文字回答。" : "日志中没有这次调用可核对的回答原文。"));
    } else {
      const heading = node("div", "call-line");
      heading.append(node("strong", "", "模型回答"));
      const content = window.meterMarkdown.render(text, heading, preview);
      answer.append(heading);
      if (truncated) answer.append(note("回答已截短，仅显示可读取的部分。"));
      answer.append(content);
    }
    if (tools.length) {
      const calls = node("div", "answer-tools");
      calls.append(node("strong", "", "本次工具调用 · " + count(tools.length)));
      tools.forEach((name, index) => {
        const tool = node("section", "answer-tool");
        const title = node("h3", "digits", name);
        if (tools.length > 1) title.prepend(node("span", "entry-index", count(index + 1)));
        tool.append(title, disclosure(node("summary", "", "调用参数"), readPart, "arguments", {index}),
          disclosure(node("summary", "", "执行结果"), readPart, "result", {index}));
        calls.append(tool);
      });
      answer.append(calls);
    }
  }

  async function load(row, output) {
    request?.abort();
    const current = new AbortController();
    request = current;
    const loading = "正在读取本次调用…";
    output.textContent = loading;
    answer.replaceChildren(note(loading));
    context.replaceChildren(windowUsage(row), note(loading));
    let data;
    try {
      data = await fetchCall(row, current.signal);
    } catch {
      data = {error:"本机日志读取失败。", retry:true};
    }
    if (current !== request) return;
    if (data.error) {
      output.textContent = data.error;
      answer.replaceChildren(note(data.error));
      context.lastChild.textContent = data.error;
      if (data.retry) for (const panel of [output, answer, context]) {
        const retry = node("button", "call-action", "重试");
        retry.type = "button";
        retry.addEventListener("click", () => load(row, output));
        panel.append(retry);
      }
      return;
    }
    context.replaceChildren(windowUsage(row, data.context_window));
    const readPart = part => fetchCall(row, current.signal, part);
    if (data.groups.length) context.append(contextViews(data.groups, readPart));
    else context.append(note("日志没有记录这次调用之前的上下文。"));
    if (data.note) context.append(note(data.note));
    function shortcut(name, preview, tab) {
      const jump = node("button", "call-jump");
      jump.type = "button";
      const summary = node("span", "", preview);
      jump.append(node("strong", "", name), summary);
      jump.addEventListener("click", () => { selectTab(tab); tab.focus(); });
      output.append(jump);
      return summary;
    }
    output.replaceChildren();
    if (data.compaction) {
      renderAnswer(data, readPart);
      shortcut("上下文压缩", "查看压缩前的上下文", $("context-tab"));
      return;
    }
    const added = data.groups.filter(g => g.added).map(g => labels[g.kind] + " × " + count(g.added));
    if (added.length) shortcut("本次新增", added.join(" · "), $("context-tab"));
    const name = data.answer ? "回答原文" : data.tools.length ? "工具调用" : "本次输出";
    const preview = shortcut(name, data.answer?.slice(0, 140).trim() || data.tools.join(" · ") || "未记录文字回答", $("answer-tab"));
    renderAnswer(data, readPart, preview);
  }

  function show(row, resetTab) {
    clear();
    dialog.dataset.provider = row.provider;
    $("call-model").textContent = row.model || "模型未记录";
    $("call-stamp").textContent = source(row) + " · " + stamp(row.ts, time);
    const output = node("div", "call-output");
    output.setAttribute("role", "status");
    usage.replaceChildren(recordDetail(row), output);
    if (resetTab) selectTab(tabs[0]);
    for (const panel of [usage, context, answer]) panel.scrollTop = 0;
    load(row, output);
  }
  return {show, clear};
};
