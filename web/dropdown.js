"use strict";

window.Dropdown = (() => {
  let open = null;

  function dismiss() {
    if (!open) return false;
    open.button.setAttribute("aria-expanded", "false");
    open.button.removeAttribute("aria-activedescendant");
    open.menu.hidden = true;
    open = null;
    return true;
  }
  function outside({target}) {
    if (open && !open.button.contains(target) && !open.menu.contains(target)) dismiss();
  }
  document.addEventListener("pointerdown", outside, true);
  document.addEventListener("focusin", outside);
  document.addEventListener("scroll", event => {
    if (open && event.target.contains(open.button)) dismiss();
  }, true);
  document.addEventListener("visibilitychange", () => { if (document.hidden) dismiss(); });
  window.addEventListener("blur", dismiss);
  window.addEventListener("resize", () => open?.position());

  return class Dropdown {
    static dismiss() { return dismiss(); }

    constructor(button, choices) {
      this.button = button;
      this.label = document.createElement("span");
      this.label.className = "dropdown-value";
      button.append(this.label);
      button.classList.add("dropdown");
      button.setAttribute("role", "combobox");
      button.setAttribute("aria-haspopup", "listbox");
      button.setAttribute("aria-expanded", "false");

      // Keep the popover outside scroll containers and clipped settings rows.
      const menu = this.menu = document.createElement("div");
      menu.id = button.id + "-options";
      menu.className = "dropdown-menu";
      menu.hidden = true;
      menu.setAttribute("role", "listbox");
      menu.setAttribute("aria-labelledby", button.id);
      button.setAttribute("aria-controls", menu.id);
      this.options = choices.map(([value, label, icon], index) => {
        const option = document.createElement("div");
        option.id = menu.id + "-" + index;
        option.dataset.value = value;
        option.setAttribute("role", "option");
        option.setAttribute("aria-selected", "false");
        if (icon) {
          const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
          const use = document.createElementNS(svg.namespaceURI, "use");
          svg.setAttribute("aria-hidden", "true");
          use.setAttribute("href", "#" + icon);
          svg.append(use);
          option.append(svg);
        }
        option.append(label);
        option.addEventListener("pointermove", () => {
          if (this.index !== index) this.highlight(index, false);
        });
        option.addEventListener("click", () => this.choose(option));
        menu.append(option);
        return option;
      });
      document.body.append(menu);
      this.set(choices[0][0]);
      menu.addEventListener("mousedown", event => event.preventDefault());
      button.addEventListener("click", () => open === this ? dismiss() : this.show());
      button.addEventListener("keydown", event => this.keydown(event));
    }

    close() {
      if (open === this) dismiss();
    }

    set(value, label) {
      const selected = this.options.find(item => item.dataset.value === String(value));
      if (!selected) return;
      if (selected !== this.selected) {
        this.selected?.setAttribute("aria-selected", "false");
        this.selected = selected;
        selected.setAttribute("aria-selected", "true");
        this.button.value = selected.dataset.value;
      }
      const text = label ?? selected.textContent;
      if (this.label.textContent !== text) this.label.textContent = text;
      if (open === this) this.position();
    }

    choose(option) {
      if (open !== this || this.button.matches(":disabled")) return;
      dismiss();
      if (option === this.selected && this.label.textContent === option.textContent) return;
      this.set(option.dataset.value);
      this.button.dispatchEvent(new Event("change", {bubbles: true}));
    }

    show() {
      if (this.button.matches(":disabled")) return;
      dismiss();
      this.button.focus({preventScroll: true});
      open = this;
      this.button.setAttribute("aria-expanded", "true");
      this.menu.hidden = false;
      this.index = this.options.indexOf(this.selected);
      this.position();
    }

    position() {
      const {button, menu} = this;
      if (!button.getClientRects().length || button.matches(":disabled")) return dismiss();
      const rect = button.getBoundingClientRect(), edge = 8, gap = 5;
      const above = rect.top - gap - edge, below = innerHeight - rect.bottom - gap - edge;
      menu.style.minWidth = Math.min(rect.width, innerWidth - edge * 2) + "px";
      const up = menu.scrollHeight + 2 > below && above > below;
      menu.style.maxHeight = (up ? above : below) + "px";
      const left = rect.left > innerWidth / 2 ? rect.right - menu.offsetWidth : rect.left;
      menu.style.left = Math.max(edge, Math.min(left, innerWidth - edge - menu.offsetWidth)) + "px";
      menu.style.top = (up ? rect.top - gap - menu.offsetHeight : rect.bottom + gap) + "px";
      this.highlight(this.index);
    }

    highlight(index, scroll = true) {
      const option = this.options[index];
      this.menu.querySelector(".highlight")?.classList.remove("highlight");
      this.index = index;
      option.classList.add("highlight");
      this.button.setAttribute("aria-activedescendant", option.id);
      if (!scroll) return;
      const top = option.offsetTop - 4, bottom = option.offsetTop + option.offsetHeight + 4;
      if (top < this.menu.scrollTop) this.menu.scrollTop = top;
      else if (bottom > this.menu.scrollTop + this.menu.clientHeight) this.menu.scrollTop = bottom - this.menu.clientHeight;
    }

    keydown(event) {
      const key = event.key, expanded = open === this;
      if (event.isComposing || event.metaKey || event.ctrlKey) return;
      if (key === "Tab") { if (expanded) dismiss(); return; }
      if (key === "Escape" && expanded) dismiss();
      else if (key === "Enter" || key === " ") {
        if (!event.repeat) expanded ? this.choose(this.options[this.index]) : this.show();
      } else if (["ArrowDown", "ArrowUp", "Home", "End"].includes(key)) {
        if (!expanded) this.show();
        const last = this.options.length - 1;
        if (key === "Home") this.highlight(0);
        else if (key === "End") this.highlight(last);
        else if (expanded) this.highlight(Math.max(0, Math.min(last, this.index + (key === "ArrowDown" ? 1 : -1))));
      } else return;
      event.preventDefault();
    }
  };
})();
