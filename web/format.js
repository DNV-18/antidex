"use strict";

window.meterFormat = (() => {
  const providers = {codex: "Codex", antigravity: "Antigravity"};
  const tiers = {default: "标准", standard: "标准", priority: "快速", fast: "快速", ultrafast: "极速", flex: "Flex", batch: "Batch API", unknown: "未记录"};
  const number = new Intl.NumberFormat("zh-CN");
  const time = new Intl.DateTimeFormat("zh-CN", {hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"});
  const dateTime = new Intl.DateTimeFormat("zh-CN", {year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"});
  const percent = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 2});
  const count = value => Number.isFinite(value) ? number.format(value) : "—";
  function yuan(value) {
    if (!Number.isFinite(value)) return "—";
    if (value > 0 && value < 0.0001) return "< ¥0.0001";
    const digits = value > 0 && value < 0.01 ? 4 : 2;
    return "¥" + value.toLocaleString("zh-CN", {minimumFractionDigits: digits, maximumFractionDigits: digits});
  }
  function stamp(seconds, format) {
    const date = new Date(seconds * 1000);
    return Number.isFinite(seconds) && Number.isFinite(date.getTime()) ? format.format(date) : "—";
  }
  function node(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text != null) el.textContent = text;
    return el;
  }
  function coverage(row, overview = false) {
    const notes = [];
    if (row.token_calls < row.calls) notes.push("已记录用量 " + count(row.token_calls) + "/" + count(row.calls) + " 次");
    if (overview && row.calls) notes.push(count(row.priced_calls) + " / " + count(row.calls) + " 次可估价");
    else if (row.priced_calls < row.calls) notes.push("可估价 " + count(row.priced_calls) + "/" + count(row.calls) + " 次");
    return notes.join(" · ");
  }
  function tier(row) { return tiers[row.tier] || row.tier || "未记录"; }
  function source(row) {
    const name = providers[row.provider] || "来源未记录";
    return row.provider === "codex" ? name + " · " + tier(row) : name;
  }
  function turnLabel(row) {
    if (row.turn_id?.startsWith("ag-task-")) return "后台任务";
    if (row.turn_id?.startsWith("ag-single-")) return "单次记录";
    if (!row.turn_number) return row.calls > 1 ? "历史对话" : "单次记录";
    return "第 " + count(row.turn_number) + " 轮";
  }

  function share(value, total) {
    if (!(total > 0) || !Number.isFinite(value)) return "";
    const ratio = value * 100 / total;
    return (ratio > 0 && ratio < .01 ? "<0.01" : percent.format(ratio)) + "%";
  }
  return {providers, time, dateTime, percent, count, yuan, stamp, node, coverage, tier, source, share, turnLabel};
})();
