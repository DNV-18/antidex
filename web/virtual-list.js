"use strict";

window.VirtualList = class VirtualList {
  #host;
  #scrollRoot;
  #estimateHeight;
  #renderRow;
  #onSizeChange;
  #count = 0;
  #width = 0;
  #heights = new Map();
  #offsets = new Float64Array(1);
  #rows = new Map();
  #spacers = [];
  #active = false;
  #frame = 0;
  #measure = false;
  #observer;

  constructor({host, scrollRoot, estimateHeight, renderRow, onSizeChange}) {
    this.#host = host;
    this.#scrollRoot = scrollRoot;
    this.#estimateHeight = estimateHeight;
    this.#renderRow = renderRow;
    this.#onSizeChange = onSizeChange;
    this.#host.style.overflowAnchor = "none";
    this.#observer = new ResizeObserver(() => {
      this.#measure = true;
      this.#schedule();
    });
  }

  setCount(count) {
    if (count < this.#count) this.clear();
    if (count === this.#count) return;
    if (!this.#count) this.#host.replaceChildren();
    this.#count = count;
    this.#offsets = new Float64Array(count + 1);
    this.#updateOffsets();
    if (this.#active) this.refresh();
    else this.#draw([]);
  }

  clear() {
    this.#forgetRows();
    this.#count = 0;
    this.#heights.clear();
    this.#offsets = new Float64Array(1);
    this.#spacers = [];
    this.#host.replaceChildren();
  }

  resume() {
    if (this.#active) return;
    this.#active = true;
    this.#scrollRoot.addEventListener("scroll", this.#schedule, {passive: true});
    this.#host.addEventListener("focusin", this.#schedule);
    this.#host.addEventListener("focusout", this.#schedule);
    this.#observer.observe(this.#scrollRoot);
    this.refresh();
  }

  suspend() {
    if (!this.#active) return;
    this.#active = false;
    this.#scrollRoot.removeEventListener("scroll", this.#schedule);
    this.#host.removeEventListener("focusin", this.#schedule);
    this.#host.removeEventListener("focusout", this.#schedule);
    this.#observer.disconnect();
    cancelAnimationFrame(this.#frame);
    this.#frame = 0;
    if (this.#count) this.#draw([]);
  }

  elementAt(index) { return this.#rows.get(index) || null; }
  offsetAt(index) { return this.#offsets[index]; }
  totalHeight() { return this.offsetAt(this.#count); }

  indexAt(offset) {
    if (!this.#count) return -1;
    let low = 0, high = this.#count;
    while (high - low > 1) {
      const mid = Math.floor((low + high) / 2);
      if (this.offsetAt(mid) <= offset) low = mid;
      else high = mid;
    }
    return low;
  }

  mount(index) {
    this.refresh(index);
    return this.elementAt(index);
  }

  measureNow() {
    this.#measure = true;
    this.refresh();
  }

  refresh(keep = -1) {
    if (!this.#active || !this.#count) return;
    const root = this.#scrollRoot;
    const hostRect = this.#host.getBoundingClientRect();
    const height = root.clientHeight;
    if (!height || !hostRect.width) return;
    const top = root.getBoundingClientRect().top + root.clientTop - hostRect.top;
    const scrollTop = root.scrollTop;
    const shift = this.#measureRows(top, hostRect.width);
    this.#draw(this.#visibleRows(top + shift, height, keep));
    if (shift) root.scrollTop = scrollTop + shift;
  }

  #schedule = () => {
    if (!this.#active || this.#frame) return;
    this.#frame = requestAnimationFrame(() => {
      this.#frame = 0;
      this.refresh();
    });
  };

  #updateOffsets() {
    for (let index = 0; index < this.#count; index++) {
      const height = this.#heights.get(index) ?? this.#estimateHeight;
      this.#offsets[index + 1] = this.offsetAt(index) + height;
    }
  }

  #measureRows(top, width) {
    const resized = this.#width !== width;
    if (!resized && !this.#measure) return 0;
    this.#measure = false;
    const anchor = top < 0 ? 0 : top >= this.totalHeight() ? this.#count : this.indexAt(top);
    const before = this.offsetAt(anchor);
    let changed = resized && this.#heights.size > 0;
    if (resized) {
      this.#width = width;
      this.#heights.clear();
    }
    for (const [index, row] of this.#rows) {
      const height = row.getBoundingClientRect().height;
      if (height > 0 && height !== this.#heights.get(index)) {
        this.#heights.set(index, height);
        changed = true;
      }
    }
    if (!changed) return 0;
    this.#updateOffsets();
    this.#onSizeChange?.();
    return this.offsetAt(anchor) - before;
  }

  #visibleRows(top, height, keep) {
    const buffer = Math.min(380, height);
    const start = Math.max(0, top - buffer), end = top + height + buffer;
    const indices = new Set();
    if (end > 0 && start < this.totalHeight()) {
      const first = this.indexAt(start), last = this.indexAt(end);
      for (let index = first; index <= last; index++) indices.add(index);
    }
    if (keep >= 0 && keep < this.#count) indices.add(keep);
    const focus = this.#host.ownerDocument.activeElement;
    for (const [index, row] of this.#rows) {
      if (row.contains(focus)) { indices.add(index); break; }
    }
    return [...indices].sort((left, right) => left - right);
  }

  #forgetRows(except = new Set()) {
    for (const [index, row] of this.#rows) {
      if (except.has(index)) continue;
      this.#observer.unobserve(row);
      row.remove();
      this.#rows.delete(index);
    }
  }

  #draw(indices) {
    this.#forgetRows(new Set(indices));
    const children = [];
    let gapCount = 0, previous = 0;
    const gapUntil = index => {
      if (index === previous) return;
      let spacer = this.#spacers[gapCount];
      if (!spacer) {
        spacer = this.#host.ownerDocument.createElement("div");
        spacer.dataset.virtualSpacer = "";
        spacer.setAttribute("aria-hidden", "true");
        this.#spacers[gapCount] = spacer;
      }
      gapCount++;
      const height = `${this.offsetAt(index) - this.offsetAt(previous)}px`;
      if (spacer.style.height !== height) spacer.style.height = height;
      children.push(spacer);
    };
    for (const index of indices) {
      gapUntil(index);
      let row = this.elementAt(index);
      if (!row) {
        row = this.#renderRow(index);
        this.#rows.set(index, row);
        this.#observer.observe(row, {box: "border-box"});
      }
      children.push(row);
      previous = index + 1;
    }
    gapUntil(this.#count);
    for (const spacer of this.#spacers.splice(gapCount)) spacer.remove();

    // Existing rows keep their relative order and stay attached, including focus.
    let next = null;
    for (let index = children.length - 1; index >= 0; index--) {
      const child = children[index];
      const movingGap = Object.hasOwn(child.dataset, "virtualSpacer") && child.nextElementSibling !== next;
      if (child.parentNode !== this.#host || movingGap) this.#host.insertBefore(child, next);
      next = child;
    }
  }
};
