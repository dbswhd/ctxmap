/* ctxmap ui — 에이전트가 받는 것을 보여 준다.
   왼쪽: 처음엔 파일 지도(파일 = 점, 파일 사이 호출이 많을수록 굵은 선). 심볼을 고르면 그 심볼을 가운데 두고
         호출자(왼쪽)·피호출자(오른쪽)·테스트(아래)만 그린다.
   오른쪽: 고른 것이 없으면 `ctxmap map` 팩, 파일·심볼을 고르면 그 `ctxmap focus` 팩. 섹션별 토큰과 들어감/빠짐.
   데이터는 `/api/repos`·`/api/graph`·`/api/pack`이 주는 것만 쓴다(서버가 읽기 전용으로 읽은 색인). */
"use strict";

(() => {
  const $ = (sel) => document.querySelector(sel);
  const svg = $("#graph");
  const NS = "http://www.w3.org/2000/svg";
  const MAX_FILES = 40;  // shortcut: 파일이 이보다 많으면 심볼 많은 순으로 자른다. 큰 레포면 디렉터리로 묶을 것
  const EGO = 6;  // 한 열에 그리는 이웃 수(서버 NEIGHBOURS와 같다)

  const state = {
    repos: [], repo: null, data: null,
    files: [], fileLinks: [],
    file: null, node: null,  // 고른 파일 경로 / 고른 심볼
    matches: [], cursor: -1,
  };
  const packs = new Map();  // `${repo}\0${target}` -> /api/pack 응답

  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmt = (n) => Number(n || 0).toLocaleString("ko-KR");
  const base = (p) => String(p).split("/").pop();
  const isTestFile = (f) => /(^|\/)(tests?|__tests__)\/|(^|\/)test_[^/]*$|_test\.\w+$|\.(test|spec)\.\w+$/.test(f);
  const SECTION = {
    source: "소스", callers: "호출자", callees: "피호출자", tests: "테스트", history: "최근 변경", "depth-2": "2단계 이웃",
    "working tree": "작업 중 파일", "entry points": "진입점", hubs: "허브", modules: "모듈", "recent commits": "최근 커밋",
    symbols: "심볼 목록",
  };

  /* ---------- 데이터 ---------- */

  async function getJSON(url) {
    const res = await fetch(url, { headers: { accept: "application/json" } });
    if (!res.ok) throw new Error(String(res.status));
    return res.json();
  }

  function fillRepos() {
    const select = $("#repo");
    select.innerHTML = state.repos.map((r) =>
      `<option value="${esc(r.name)}">${esc(r.name)}${r.available ? "" : " (색인 없음)"}</option>`).join("");
    select.hidden = state.repos.length < 2;  // 레포가 하나면 고를 것이 없다
  }

  async function load(name) {
    state.repo = name;
    try { localStorage.setItem("ctxmap.ui.repo", name); } catch (_) { /* 저장 못 해도 그냥 연다 */ }
    const select = $("#repo");
    if (select.value !== name) select.value = name;
    let data;
    try {
      data = await getJSON(`/api/graph?repo=${encodeURIComponent(name)}`);
    } catch (err) {
      if (state.repo !== name) return;  // 레포를 바꾼 뒤 도착한 이전 응답은 버린다
      return showEmpty(`그래프를 읽지 못했습니다 (${esc(err.message)}).`);
    }
    if (state.repo !== name) return;  // 빠르게 레포를 바꾸면 늦은 응답이 새 화면을 덮어쓰지 않게
    state.data = data;
    if (!data.available) {
      return showEmpty(data.reason === "missing"
        ? `이 레포에는 아직 색인이 없습니다.<br>레포 루트에서 <code>ctxmap map</code>을 한 번 돌리면 열립니다.`
        : `색인 파일을 읽지 못했습니다.<br><code>ctxmap index --full</code>로 다시 만들면 열립니다.`);
    }
    $("#hint").hidden = true;
    $("#q").value = "";
    buildFiles(data);
    choose(null, null);
  }

  function showEmpty(html) {
    state.data = null;
    state.file = state.node = null;
    svg.innerHTML = "";
    const hint = $("#hint");
    hint.innerHTML = html;
    hint.hidden = false;
    $("#back").hidden = true;
    $("#pack").innerHTML = "";
  }

  /* ---------- 파일 지도 배치 ---------- */

  function buildFiles(data) {
    const drawn = new Set(data.nodes.map((n) => n.file));
    const files = data.files.filter((f) => f.symbols > 0 && drawn.has(f.path))
      .sort((a, b) => b.symbols - a.symbols).slice(0, MAX_FILES);
    const index = new Map(files.map((f, i) => [f.path, i]));
    const weight = new Map();
    for (const l of data.links) {
      const a = index.get(data.nodes[l.source]?.file), b = index.get(data.nodes[l.target]?.file);
      if (a === undefined || b === undefined || a === b) continue;
      const key = a < b ? `${a}-${b}` : `${b}-${a}`;
      weight.set(key, (weight.get(key) || 0) + 1);
    }
    state.fileLinks = [...weight].map(([key, w]) => { const [a, b] = key.split("-").map(Number); return { a, b, w }; });
    // 점균처럼 약한 관은 끊는다: 모든 파일을 잇는 가장 굵은 뼈대(최대 신장 트리)와 상위 25% 관만 남긴다
    const byWeight = [...state.fileLinks].sort((p, q) => q.w - p.w);
    const cut = byWeight[Math.floor(byWeight.length * 0.25)]?.w ?? Infinity;
    const root = new Map();
    const find = (x) => { while (root.has(x) && root.get(x) !== x) x = root.get(x); return x; };
    for (const l of byWeight) {
      const ra = find(l.a), rb = find(l.b);
      l.kept = l.w >= cut || ra !== rb;
      if (ra !== rb) root.set(ra, rb);
    }
    state.files = files.map((f, i) => {
      const angle = i * 2.399;  // 황금각으로 흩어 놓고 시작
      return { ...f, x: Math.cos(angle) * (60 + i * 8), y: Math.sin(angle) * (60 + i * 8), vx: 0, vy: 0,
        r: 5 + Math.sqrt(f.symbols) * 2.2, test: isTestFile(f.path) };
    });
    const F = state.files;
    for (let step = 0, alpha = 1; step < 400; step++, alpha *= 0.99) {
      for (let i = 0; i < F.length; i++) for (let j = i + 1; j < F.length; j++) {
        const a = F[i], b = F[j];
        let dx = b.x - a.x, dy = b.y - a.y;
        const d = Math.hypot(dx, dy) || 0.01;
        const room = a.r + b.r + 70;  // 이름표 자리까지 띄운다
        const f = (d < room ? (room - d) * 0.5 : 0) + 1800 * alpha / (d * d);
        dx /= d; dy /= d;
        a.vx -= dx * f; a.vy -= dy * f; b.vx += dx * f; b.vy += dy * f;
      }
      for (const { a, b, w } of state.fileLinks) {
        const p = F[a], q = F[b];
        const dx = q.x - p.x, dy = q.y - p.y, d = Math.hypot(dx, dy) || 1;
        const f = (d - 120) * 0.004 * Math.min(4, 1 + Math.log2(w)) * alpha;
        p.vx += dx / d * f; p.vy += dy / d * f; q.vx -= dx / d * f; q.vy -= dy / d * f;
      }
      for (const n of F) {
        n.vx -= n.x * 0.004 * alpha; n.vy -= n.y * 0.004 * alpha;
        n.vx *= 0.6; n.vy *= 0.6; n.x += n.vx; n.y += n.vy;
      }
    }
  }

  /* ---------- 그리기 ---------- */

  function el(name, attrs = {}, text) {
    const node = document.createElementNS(NS, name);
    for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function size() {
    return { w: Math.max(1, svg.clientWidth), h: Math.max(1, svg.clientHeight) };
  }

  function render() {
    svg.innerHTML = "";
    if (!state.data) return;
    // 관과 덩어리를 흐렸다가 알파를 다시 세우면 만나는 자리가 점균처럼 녹아 붙는다(goo 필터)
    svg.innerHTML = `<defs><filter id="goo" x="-10%" y="-10%" width="120%" height="120%">`
      + `<feGaussianBlur in="SourceGraphic" stdDeviation="2.2" result="b"/>`
      + `<feColorMatrix in="b" mode="matrix" values="1 0 0 0 0  0 1 0 0 0  0 0 1 0 0  0 0 0 14 -5" result="g"/>`
      + `<feComposite in="SourceGraphic" in2="g" operator="atop"/></filter></defs>`;
    if (state.node) drawEgo(state.node); else drawFiles();
  }

  function slimeLayer() {
    return el("g", { class: "slime", filter: "url(#goo)", "aria-hidden": "true" });
  }

  // 관 하나: 곧은 선 대신 살짝 휜 곡선. 휘는 방향은 두 끝 좌표로 정해 다시 그려도 같다.
  function tube(x1, y1, x2, y2, width, cls = "") {
    const dx = x2 - x1, dy = y2 - y1, len = Math.hypot(dx, dy) || 1;
    const bend = (((Math.round(x1 * 7 + y2 * 13) % 7) - 3) / 3) * Math.min(40, len * 0.12);
    const mx = (x1 + x2) / 2 - (dy / len) * bend, my = (y1 + y2) / 2 + (dx / len) * bend;
    return el("path", { d: `M${x1},${y1} Q${mx},${my} ${x2},${y2}`, class: `tube ${cls}`, "stroke-width": width });
  }

  function drawFiles() {
    const { w, h } = size();
    const F = state.files;
    if (!F.length) return;
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const n of F) { x0 = Math.min(x0, n.x - n.r); x1 = Math.max(x1, n.x + n.r); y0 = Math.min(y0, n.y - n.r); y1 = Math.max(y1, n.y + n.r + 18); }
    const top = 64, pad = 56;
    const k = Math.min(1.4, (w - pad * 2) / Math.max(1, x1 - x0), (h - top - pad) / Math.max(1, y1 - y0));
    const X = (x) => w / 2 + (x - (x0 + x1) / 2) * k;
    const Y = (y) => top + (h - top - pad / 2) / 2 + (y - (y0 + y1) / 2) * k;
    const sel = state.file ? F.find((f) => f.path === state.file) : null;
    const near = new Set();
    for (const { a, b } of state.fileLinks) { if (F[a] === sel) near.add(F[b]); if (F[b] === sel) near.add(F[a]); }

    const rad = (f) => Math.max(4, f.r * Math.min(1, k + 0.2));
    // 관 굵기 = 두 파일 사이 호출 수. 고른 파일이 있으면 그 파일의 관만 노랗게 남는다.
    const slime = slimeLayer();
    const tubes = [...state.fileLinks].sort((p, q) => p.w - q.w);
    for (const { a, b, w: weight, kept } of tubes) {
      const p = F[a], q = F[b];
      const on = !sel || p === sel || q === sel;
      if (!kept && !(sel && on)) continue;  // 끊긴 관은 고른 파일의 것만 다시 보인다
      slime.append(tube(X(p.x), Y(p.y), X(q.x), Y(q.y), Math.min(9, 2.2 + Math.log2(weight + 1) * 1.3),
        on ? (p.test || q.test ? "test" : "") : "dim"));
    }
    for (const f of F) {
      const cls = ["blob", f.test ? "test" : "", f === sel ? "sel" : "", sel && f !== sel && !near.has(f) ? "dim" : ""].join(" ");
      slime.append(el("circle", { cx: X(f.x), cy: Y(f.y), r: rad(f) * 1.15, class: cls }));
    }
    svg.append(slime);

    // 이름표는 큰 파일부터 자리를 잡고, 겹치면 작은 쪽 이름을 숨긴다(좁은 화면). 고른 파일과 이웃은 늘 보인다.
    const shown = new Set(), boxes = [];
    const order = [...F].sort((a, b) => (b === sel || near.has(b)) - (a === sel || near.has(a)) || b.symbols - a.symbols);
    for (const f of order) boxes.push({ x1: X(f.x) - rad(f), x2: X(f.x) + rad(f), y1: Y(f.y) - rad(f), y2: Y(f.y) + rad(f) });
    for (const f of order) {
      const half = base(f.path).length * 3.4, y = Y(f.y) + rad(f) + 4;
      const box = { x1: X(f.x) - half, x2: X(f.x) + half, y1: y, y2: y + 14 };
      const own = boxes.filter((o) => !(o.x1 === X(f.x) - rad(f) && o.y1 === Y(f.y) - rad(f)));
      const crowded = own.some((o) => !(box.x2 < o.x1 || box.x1 > o.x2 || box.y2 < o.y1 || box.y1 > o.y2));
      if (crowded && f !== sel && !near.has(f)) continue;
      shown.add(f);
      boxes.push(box);
    }

    const dots = el("g", { class: "files" });
    for (const f of F) {
      const cls = ["file", f.test ? "test" : "", f === sel ? "sel" : "", sel && f !== sel && !near.has(f) ? "dim" : ""].join(" ");
      const g = el("g", { class: cls, transform: `translate(${X(f.x)},${Y(f.y)})`, tabindex: 0, role: "button",
        "aria-label": `${f.path}, 심볼 ${f.symbols}개` });
      g.append(el("title", {}, `${f.path} · 심볼 ${f.symbols}개`));
      g.append(el("circle", { r: rad(f) + 4 }));  // 누르는 자리(보이는 덩어리는 slime 층에 있다)
      if (shown.has(f)) g.append(el("text", { y: rad(f) * 1.15 + 15, "text-anchor": "middle" }, base(f.path)));
      g.addEventListener("click", () => choose(f.path, null));
      g.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); choose(f.path, null); } });
      dots.append(g);
    }
    svg.append(dots);
  }

  function nodeOf(item) {
    return state.data.nodes.find((n) => n.name === item.name && n.file === item.file) || null;
  }

  function drawEgo(n) {
    const { w, h } = size();
    const top = 72;
    const cx = w / 2, cy = top + (h - top) * 0.36;
    const colL = Math.max(150, w * 0.2), colR = w - Math.max(150, w * 0.2);
    const g = el("g", { class: "ego" });
    const slime = slimeLayer();
    g.append(slime);

    const STEP = 52;
    const heading = (title, shown, total, x, y, anchor) => g.append(el("text", { x, y, class: "col", "text-anchor": anchor },
      `${title} ${total > shown ? `${shown} / ${total}` : shown}`));
    // 호출자·피호출자: 고른 심볼 높이를 가운데로 세로 한 줄
    const column = (title, items, total, x, anchor, toCenter) => {
      if (!items.length) return;
      const y0 = cy - (STEP * (items.length - 1)) / 2;
      heading(title, items.length, total, x, y0 - 30, anchor);
      items.forEach((it, i) => {
        const y = y0 + i * STEP;
        const c = 0.45 * Math.abs(cx - x), s = Math.sign(cx - x);
        slime.append(el("path", { class: "tube", "stroke-width": 4,
          d: `M${x},${y} C${x + c * s},${y} ${cx - c * s},${cy} ${cx},${cy}` }));
        slime.append(el("circle", { cx: x, cy: y, r: 6, class: `blob${nodeOf(it) ? "" : " test"}` }));
        g.append(neighbour(it, x, y, anchor));
      });
    };
    column("호출자", (n.callers || []).slice(0, EGO), n.caller_count || 0, colL, "end", true);
    column("피호출자", (n.downstream || []).slice(0, EGO), n.downstream_count || 0, colR, "start", false);

    // 테스트: 고른 심볼 아래로 세로 한 줄(이름이 길어 가로로 늘어놓으면 겹친다)
    const tests = (n.tests || []).slice(0, 4);
    if (tests.length) {
      const ty = cy + 96;
      heading("테스트", tests.length, n.test_count || 0, cx + 18, ty - 26, "start");
      slime.append(tube(cx, cy, cx, ty + (tests.length - 1) * 44, 3, "test"));  // 관 하나에 테스트가 매달린다
      tests.forEach((t, i) => {
        const y = ty + i * 44;
        slime.append(el("circle", { cx, cy: y, r: 5, class: "blob test" }));
        g.append(neighbour(t, cx, y, "start"));
      });
    }

    slime.append(el("circle", { cx, cy, r: 15, class: "blob" }));
    const me = el("g", { class: "me", transform: `translate(${cx},${cy})` });
    me.append(el("text", { y: -26, "text-anchor": "middle", class: "name" }, n.name));
    me.append(el("text", { y: 34, "text-anchor": "middle", class: "where" }, `${base(n.file)}:${n.line}`));
    g.append(me);
    svg.append(g);
  }

  function neighbour(it, x, y, anchor) {
    const target = nodeOf(it);
    const g = el("g", { class: `nb${target ? "" : " off"}`, transform: `translate(${x},${y})` });
    const dx = anchor === "end" ? -14 : anchor === "start" ? 14 : 0;
    const dy = anchor === "middle" ? 16 : 0;
    g.append(el("circle", { r: 10 }));  // 누르는 자리
    g.append(el("text", { x: dx, y: dy - (anchor === "middle" ? 0 : 1), "text-anchor": anchor, class: "name" }, it.name));
    g.append(el("text", { x: dx, y: dy + 14, "text-anchor": anchor, class: "where" }, `${base(it.file)}:${it.line}`));
    g.append(el("title", {}, `${it.file}:${it.line}${target ? "" : " · 그래프에 없는 심볼"}`));
    if (target) {
      g.setAttribute("tabindex", 0);
      g.setAttribute("role", "button");
      g.addEventListener("click", () => choose(target.file, target));
      g.addEventListener("keydown", (e) => { if (e.key === "Enter") choose(target.file, target); });
    }
    return g;
  }

  /* ---------- 고르기 ---------- */

  function choose(file, node) {
    state.file = file;
    state.node = node;
    $("#back").hidden = !node;
    render();
    showPack();
  }

  async function showPack() {
    const file = state.file, node = state.node;
    const target = node ? node.name : file || "";
    const key = `${state.repo}\u0000${target}`;
    let pack = packs.get(key);
    if (!pack) {
      try {
        pack = await getJSON(`/api/pack?repo=${encodeURIComponent(state.repo)}&target=${encodeURIComponent(target)}`);
      } catch (err) {
        pack = { available: false };
      }
      packs.set(key, pack);
    }
    if (state.file !== file || state.node !== node || !state.data) return;  // 그사이 다른 것을 골랐다
    $("#pack").innerHTML = renderPack(pack, file, node);
  }

  function renderPack(pack, file, node) {
    if (!pack.available) return `<p class="empty">팩을 만들지 못했습니다.</p>`;
    const cmd = pack.cmd === "map" ? "ctxmap map" : `ctxmap focus ${pack.target}`;
    const title = node ? node.name : file ? base(file) : state.data.repo;
    const loc = node ? `<code>${esc(node.file)}:${node.line}</code>` : file ? `<code>${esc(file)}</code>`
      : "레포 지도입니다. 파일을 누르면 그 파일의 팩으로 바뀝니다.";
    const kept = pack.sections.filter((s) => s.kept);
    const bar = kept.map((s) => `<i style="width:${(100 * s.tokens / pack.budget).toFixed(2)}%"></i>`).join("");
    const name = (s) => SECTION[s.name] || s.name;
    const rows = pack.sections.map((s) => s.kept
      ? `<details class="sec"><summary><span>${esc(name(s))}${s.truncated ? " (줄임)" : ""}</span><span>${fmt(s.tokens)}</span></summary><pre>${esc(s.text)}</pre></details>`
      : `<div class="sec out"><span>${esc(name(s))}</span><span>${fmt(s.tokens)} · 빠짐</span></div>`).join("");
    const dropped = pack.sections.some((s) => !s.kept);
    const r = pack.resolved;
    const note = node && r && (r.file !== node.file || r.line !== node.line)
      ? `<p class="note">이 이름으로는 <code>${esc(r.file)}:${r.line}</code>의 정의가 잡힙니다.</p>` : "";
    const syms = file && !node ? fileSymbols(file) : "";
    return `<div class="head">`
      + `<p class="what">에이전트가 <code>${esc(cmd)}</code>로 받는 것</p>`
      + `<h1 class="title">${esc(title)}</h1><p class="loc">${loc}</p>`
      + `<p class="tokens"><b>${fmt(pack.tokens)}</b><span>/ ${fmt(pack.budget)} 토큰</span></p>`
      + `<div class="meter" role="img" aria-label="예산 ${fmt(pack.budget)} 토큰 중 ${fmt(pack.tokens)}">${bar}</div>`
      + (dropped ? `<p class="why">예산을 넘는 첫 섹션부터 아래는 빠집니다.</p>` : "")
      + note + `</div>`
      + syms
      + `<div class="secs">${rows}</div>`;
  }

  function fileSymbols(file) {
    const list = state.data.nodes.filter((n) => n.file === file && n.kind !== "module")
      .sort((a, b) => b.degree - a.degree).slice(0, 16);
    if (!list.length) return "";
    return `<div class="syms"><p>심볼</p>${list.map((n) =>
      `<button type="button" data-id="${n.id}">${esc(n.name)}</button>`).join("")}</div>`;
  }

  $("#pack").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-id]");
    if (!btn) return;
    const n = state.data.nodes.find((x) => String(x.id) === btn.dataset.id);
    if (n) choose(n.file, n);
  });

  /* ---------- 입력 ---------- */

  $("#back").addEventListener("click", () => choose(state.file, null));

  $("#q").addEventListener("input", (e) => {
    const q = e.target.value.trim().toLowerCase();
    state.cursor = -1;
    state.matches = q && state.data ? state.data.nodes.filter((n) => n.kind !== "module" && n.name.toLowerCase().includes(q))
      .sort((a, b) => (a.name.toLowerCase() === q ? -1 : 0) - (b.name.toLowerCase() === q ? -1 : 0) || b.degree - a.degree) : [];
  });

  $("#q").addEventListener("keydown", (e) => {
    if (e.key !== "Enter" || !state.matches.length) return;
    state.cursor = (state.cursor + (e.shiftKey ? -1 : 1) + state.matches.length) % state.matches.length;  // Enter 다음, Shift+Enter 이전
    const n = state.matches[state.cursor];
    choose(n.file, n);
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      e.target.blur?.();
      if (state.node) choose(state.file, null); else if (state.file) choose(null, null);
    }
    if (e.key === "/" && !["INPUT", "SELECT"].includes(document.activeElement?.tagName)) {
      e.preventDefault();
      $("#q").focus();
    }
  });

  $("#repo").addEventListener("change", (e) => load(e.target.value));

  new ResizeObserver(() => render()).observe(svg);

  /* ---------- 시작 ---------- */

  async function init() {
    let data;
    try {
      data = await getJSON("/api/repos");
    } catch (err) {
      return showEmpty(`레포 목록을 읽지 못했습니다 (${esc(err.message)}).`);
    }
    state.repos = data.repos || [];
    fillRepos();
    if (!state.repos.length) {
      return showEmpty("색인이 있는 레포가 없습니다.<br>레포 루트에서 <code>ctxmap map</code>을 한 번 돌린 뒤 다시 열면 나타납니다.");
    }
    let last = null;
    try { last = localStorage.getItem("ctxmap.ui.repo"); } catch (_) { /* 무시 */ }
    const known = state.repos.find((r) => r.name === last);
    const pick = (known || state.repos.find((r) => r.available) || state.repos[0]).name;
    load(pick);
  }

  init();
})();
