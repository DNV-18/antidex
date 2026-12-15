"use strict";

window.meterMarkdown = (() => {
  const {node} = window.meterFormat;
  const parser = window.webkit?.messageHandlers?.markdown;
  const blocks = new Set(["p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "blockquote", "hr", "br"]);

  function copyButton(label, source, content, showSource) {
    const button = node("button", "call-action", label);
    button.type = "button";
    button.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(source);
        button.textContent = "已复制";
        setTimeout(() => { button.textContent = label; }, 1500);
      } catch {
        if (!content.isConnected) return;
        showSource?.();
        window.getSelection().selectAllChildren(content);
        button.textContent = "按 ⌘C 复制";
      }
    });
    return button;
  }

  // Only create known elements. Model text, including raw HTML, stays text.
  function inline(span, compact = false) {
    if (typeof span === "string") return document.createTextNode(span);
    if (span.tag === "br") return node("br");
    let el = document.createTextNode(span.text);
    for (const tag of ["code", "em", "strong", "del"]) {
      if (!span[tag]) continue;
      const wrap = node(tag);
      wrap.append(el);
      el = wrap;
    }
    if (span.image) {
      const label = node("span", "md-image", "图片");
      if (span.text !== "\ufffc" && span.text) label.append(" · ", el);
      el = label;
    }
    if (!compact && span.href?.startsWith("https://")) {
      const link = node("a");
      link.href = link.title = span.href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.append(el);
      el = link;
    }
    return el;
  }

  function table(block) {
    const wrap = node("div", "md-table"), grid = node("table");
    const body = grid.createTBody();
    for (const row of block.children) {
      const header = row.tag === "thead";
      const tr = (header ? grid.createTHead() : body).insertRow();
      const cells = new Map(row.children.map(cell => [cell.column, cell]));
      // Foundation omits runs for empty cells. Use the original column indices.
      block.columns.forEach((align, i) => {
        const td = node(header ? "th" : "td");
        if (header) td.scope = "col";
        td.style.textAlign = ["left", "center", "right"][align];
        for (const part of cells.get(i)?.children || []) td.append(inline(part));
        tr.append(td);
      });
    }
    wrap.append(grid);
    return wrap;
  }

  function element(block) {
    if (block.tag === "table") return table(block);
    if (block.tag === "pre") {
      const wrapper = node("div", "md-code"), head = node("div", "md-code-head");
      const pre = node("pre"), code = node("code");
      for (const part of block.children) code.append(inline(part));
      head.append(node("span", "", block.language || "代码"), copyButton("复制代码", code.textContent, code));
      pre.append(code);
      wrapper.append(head, pre);
      return wrapper;
    }
    if (!blocks.has(block.tag)) return inline(block);
    const el = node(block.tag);
    if (block.tag === "li" && block.value != null) el.value = block.value;
    if (block.tag !== "hr") for (const item of block.children || []) el.append(element(item));
    return el;
  }

  // A shortcut is itself a button. Keep only the first line's inline formatting,
  // without embedding another clickable control or showing Markdown syntax.
  function excerpt(tree) {
    let first = tree.find(item => item.tag !== "hr");
    while (first?.children?.[0]?.children) first = first.children[0];
    if (!first) return null;
    const fragment = node(/^h[1-6]$/.test(first.tag) ? "strong" : first.tag === "pre" ? "code" : "span");
    let remaining = 140;
    for (const part of first.children || [first]) {
      if (part.tag === "br" || !remaining) break;
      const original = typeof part === "string" ? part : part.text;
      if (!original) continue;
      const text = original.slice(0, remaining).split("\n", 1)[0].replace(/[\uD800-\uDBFF]$/, "");
      fragment.append(inline(typeof part === "string" ? text : {...part, text}, true));
      remaining -= text.length;
      if (text.length !== original.length) break;
    }
    return fragment;
  }

  function render(source, actions, preview) {
    const content = node("div", "call-text", source);
    let rendered, toggle, raw = false;
    function showSource(value) {
      raw = value;
      content.classList.toggle("markdown", !raw);
      if (raw) content.textContent = source;
      else content.replaceChildren(...rendered);
      if (toggle) toggle.textContent = raw ? "预览" : "原文";
    }
    if (actions) {
      toggle = node("button", "call-action", "原文");
      toggle.type = "button";
      toggle.hidden = true;
      toggle.addEventListener("click", () => showSource(!raw));
      actions.append(toggle, copyButton("复制原文", source, content, () => showSource(true)));
    }
    if (parser) parser.postMessage(source).then(tree => {
      if (!content.isConnected || !tree.length) return;
      rendered = tree.map(element);
      if (toggle) toggle.hidden = false;
      if (!raw) showSource(false);
      if (preview) preview.replaceChildren(excerpt(tree) || "查看回答");
    }).catch(() => { /* Keep the original selectable text if parsing fails. */ });
    return content;
  }
  return {render, copyButton};
})();
