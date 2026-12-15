// Run inside the native WKWebView created by markdown.m.
async function exerciseMarkdown() {
  function check(ok, message) { if (!ok) throw Error(message); }
  const actions = document.createElement("div"), preview = document.createElement("span");
  const sample = [
    "## **模型回答**", "", "> 参考 [说明](https://example.com/)", "",
    "| 左 | 中 | 右 |", "|---|:---:|---:|", "| A | | C |", "",
    "1. *检查* `code`", "2. ~~忽略~~", "",
    "```js", "const value = '**code**';", "```", "",
    "<script>window.unexpected=true</script>", "",
    "[无效](javascript:void(0)) ![图片](/pixel)", ""
  ].join("\n");
  const content = window.meterMarkdown.render(sample, actions, preview);
  document.body.append(actions, preview, content);
  while (!content.classList.contains("markdown")) await new Promise(resolve => setTimeout(resolve, 10));
  const find = s => content.querySelector(s);
  check(find("h2 strong")?.textContent === "模型回答" && preview.textContent === "模型回答", "heading and preview");
  check(find("blockquote a")?.protocol === "https:" && content.querySelectorAll("a").length === 1, "links");
  check(!find("img,script,iframe,object") && !window.unexpected, "HTML and images must be inert");
  check(find("tr td:nth-child(3)")?.textContent === "C", "empty table cells");
  check(find("ol li em") && find("li code") && find("li del"), "nested markup");
  check(find("pre code")?.textContent.includes("**code**") && !find("pre strong"), "code stays literal");
  actions.firstElementChild.click();
  check(content.textContent === sample, "exact original");
  actions.firstElementChild.click();
  check(find("h2 strong"), "switch back to preview");
}
