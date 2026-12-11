/* ctxmap ui — 에이전트가 받는 것을 보여 준다.
   오른쪽: 아무것도 고르지 않으면 `ctxmap map` 팩, 노드를 고르면 그 심볼의 `ctxmap focus` 팩.
   왼쪽: 고르는 곳. 외부 라이브러리 없이 힘 기반 배치를 직접 계산한다.
   데이터는 `/api/repos`·`/api/graph`·`/api/pack`이 주는 것만 쓴다(서버가 읽기 전용으로 읽은 색인). */
"use strict";

(() => {
  const $ = (sel) => document.querySelector(sel);
  const canvas = $("#graph");
  const ctx = canvas.getContext("2d");

  const state = {
    repos: [], repo: null, data: null,
    nodes: [], links: [],
    view: { x: 0, y: 0, k: 1 },
    selected: null, hovered: null, matches: new Set(), cursor: -1,
    sim: { alpha: 0, running: false }, drag: null,
    size: { w: 0, h: 0, dpr: 1 },
  };
  const packs = new Map();  // `${repo}\0${target}` -> /api/pack 응답

  let color = null;
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmt = (n) => Number(n || 0).toLocaleString("ko-KR");
  const isTestFile = (f) => /(^|\/)(tests?|__tests__)\/|(^|\/)test_[^/]*$|_test\.\w+$|\.(test|spec)\.\w+$/.test(f);
  const SECTION = {
    source: "소스", callers: "호출자", callees: "피호출자", tests: "테스트", history: "최근 변경", "depth-2": "2단계 이웃",
    "working tree": "작업 중 파일", "entry points": "진입점", hubs: "허브", modules: "모듈", "recent commits": "최근 커밋",
  };

  function readColors() {
    const cs = getComputedStyle(document.documentElement);
    const get = (name) => cs.getPropertyValue(name).trim();
    color = { bg: get("--bg"), text: get("--text"), sub: get("--sub"), faint: get("--faint"), rule: get("--rule"), blue: get("--blue"),
      font: getComputedStyle(document.body).fontFamily };
  }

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
    buildSim(data);
    presettle(240);
    fit();
    showPack(null);
  }

  function showEmpty(html) {
    state.data = null;
    state.selected = null;
    state.nodes = [];
    state.links = [];
    const hint = $("#hint");
    hint.innerHTML = html;
    hint.hidden = false;
    $("#pack").innerHTML = "";
    draw();
  }

  /* ---------- 배치 ---------- */

  function buildSim(data) {
    const maxDegree = Math.max(1, ...data.nodes.map((n) => n.degree));
    const count = data.nodes.length;
    state.nodes = data.nodes.map((n, i) => {
      const angle = (i / Math.max(1, count)) * Math.PI * 2 * 3;
      const radius = 40 + Math.sqrt(i + 1) * 26;
      return {
        ...n, i, x: Math.cos(angle) * radius, y: Math.sin(angle) * radius, vx: 0, vy: 0,
        r: 2.6 + 8 * Math.sqrt(n.degree / maxDegree), test: isTestFile(n.file),
      };
    });
    state.links = data.links
      .map((l) => ({ ...l, a: state.nodes[l.source], b: state.nodes[l.target] }))
      .filter((l) => l.a && l.b);
    const byDegree = [...state.nodes].sort((a, b) => b.degree - a.degree);
    state.nodes.forEach((n) => { n.label = false; });
    byDegree.slice(0, 10).forEach((n) => { n.label = true; });
    state.selected = null;
    state.matches.clear();
    $("#q").value = "";
  }

  function tick() {
    const nodes = state.nodes;
    const alpha = state.sim.alpha;
    const charge = 5200 * alpha;
    for (let i = 0; i < nodes.length; i++) {
      const a = nodes[i];
      for (let j = i + 1; j < nodes.length; j++) {
        const b = nodes[j];
        let dx = b.x - a.x, dy = b.y - a.y;
        let d2 = dx * dx + dy * dy;
        if (d2 > 400000) continue;
        if (d2 < 1) { d2 = 1; dx = (Math.random() - 0.5) * 0.6; dy = (Math.random() - 0.5) * 0.6; }
        const d = Math.sqrt(d2);
        const f = charge / d2;
        const ux = dx / d, uy = dy / d;
        a.vx -= ux * f; a.vy -= uy * f;
        b.vx += ux * f; b.vy += uy * f;
      }
    }
    for (const link of state.links) {
      const a = link.a, b = link.b;
      const dx = b.x - a.x, dy = b.y - a.y;
      const d = Math.sqrt(dx * dx + dy * dy) || 1;
      const rest = 74 + a.r + b.r;
      const f = (d - rest) * 0.012 * alpha;
      const ux = dx / d, uy = dy / d;
      a.vx += ux * f; a.vy += uy * f;
      b.vx -= ux * f; b.vy -= uy * f;
    }
    for (const n of nodes) {
      if (n.fixed) { n.vx = 0; n.vy = 0; continue; }
      n.vx -= n.x * 0.0009 * alpha;
      n.vy -= n.y * 0.0009 * alpha;
      n.vx *= 0.82; n.vy *= 0.82;
      const speed = Math.hypot(n.vx, n.vy);
      if (speed > 12) { n.vx *= 12 / speed; n.vy *= 12 / speed; }
      n.x += n.vx; n.y += n.vy;
    }
    state.sim.alpha = alpha * 0.985;
  }

  function presettle(steps) {
    state.sim.alpha = 1;
    for (let i = 0; i < steps; i++) tick();
  }

  function kick(alpha) {
    state.sim.alpha = Math.max(state.sim.alpha, alpha);
    if (!state.sim.running) {
      state.sim.running = true;
      requestAnimationFrame(frame);
    }
  }

  function frame() {
    if (state.sim.alpha > 0.004 || state.drag) {
      tick();
      draw();
      requestAnimationFrame(frame);
    } else {
      state.sim.running = false;
      draw();
    }
  }

  /* ---------- 그래프 ---------- */

  function resize() {
    const dpr = window.devicePixelRatio || 1;
    const w = Math.max(1, Math.floor(canvas.clientWidth));
    const h = Math.max(1, Math.floor(canvas.clientHeight));
    state.size = { w, h, dpr };
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    draw();
  }

  function toWorld(px, py) {
    return { x: (px - state.view.x) / state.view.k, y: (py - state.view.y) / state.view.k };
  }

  function fit() {
    if (!state.nodes.length) return;
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const n of state.nodes) {
      minX = Math.min(minX, n.x); maxX = Math.max(maxX, n.x);
      minY = Math.min(minY, n.y); maxY = Math.max(maxY, n.y);
    }
    const pad = 48, top = 56;  // 위쪽은 검색 줄 자리
    const k = Math.min(1.6, Math.max(0.2,
      Math.min((state.size.w - pad * 2) / Math.max(1, maxX - minX), (state.size.h - pad * 2 - top) / Math.max(1, maxY - minY))));
    state.view.k = k;
    state.view.x = state.size.w / 2 - ((minX + maxX) / 2) * k;
    state.view.y = top + (state.size.h - top) / 2 - ((minY + maxY) / 2) * k;
    draw();
  }

  function neighbours(sel) {
    const near = new Set();
    if (!sel) return near;
    for (const l of state.links) {
      if (l.a === sel) near.add(l.b);
      else if (l.b === sel) near.add(l.a);
    }
    return near;
  }

  function draw() {
    if (!color) readColors();
    const { w, h, dpr } = state.size;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    if (!state.nodes.length) return;
    const sel = state.selected;
    const near = neighbours(sel);
    const searching = state.matches.size > 0;
    const lit = (n) => (sel ? n === sel || near.has(n) : searching ? state.matches.has(n) : true);
    const k = state.view.k;
    ctx.save();
    ctx.translate(state.view.x, state.view.y);
    ctx.scale(k, k);

    // 선: 평소엔 아주 옅게, 고른 심볼의 선만 파랑
    ctx.lineWidth = 1 / k;
    ctx.strokeStyle = color.rule;
    ctx.globalAlpha = sel || searching ? 0.5 : 1;
    ctx.beginPath();
    for (const l of state.links) {
      if (sel && (l.a === sel || l.b === sel)) continue;
      ctx.moveTo(l.a.x, l.a.y); ctx.lineTo(l.b.x, l.b.y);
    }
    ctx.stroke();
    if (sel) {
      ctx.globalAlpha = 0.7;
      ctx.strokeStyle = color.blue;
      ctx.beginPath();
      for (const l of state.links) {
        if (l.a !== sel && l.b !== sel) continue;
        ctx.moveTo(l.a.x, l.a.y); ctx.lineTo(l.b.x, l.b.y);
      }
      ctx.stroke();
    }

    // 점: 코드는 회색, 테스트는 옅게, 고른 것은 파랑
    for (const n of state.nodes) {
      const on = lit(n);
      ctx.globalAlpha = on ? 1 : 0.25;
      ctx.beginPath();
      ctx.arc(n.x, n.y, n === sel ? n.r + 2 / k : n.r, 0, Math.PI * 2);
      if (n.kind === "module") {
        ctx.lineWidth = 1.5 / k;
        ctx.strokeStyle = n === sel ? color.blue : color.faint;
        ctx.stroke();
      } else {
        ctx.fillStyle = n === sel ? color.blue : sel && on ? color.text : n.test ? color.faint : color.sub;
        ctx.fill();
      }
      if (n === state.hovered && n !== sel) {
        ctx.globalAlpha = 1;
        ctx.lineWidth = 1.5 / k;
        ctx.strokeStyle = color.blue;
        ctx.beginPath();
        ctx.arc(n.x, n.y, n.r + 3 / k, 0, Math.PI * 2);
        ctx.stroke();
      }
    }

    // 이름: 허브 몇 개, 고른 것과 그 이웃(적을 때), 검색 결과, 호버
    const strongOf = (n) => n === sel || n === state.hovered;
    const show = (n) => strongOf(n)
      || (sel ? near.has(n) && near.size <= 14 : searching ? state.matches.has(n) && state.matches.size <= 40 : n.label);
    const labels = state.nodes.filter(show).sort((a, b) => strongOf(b) - strongOf(a) || b.degree - a.degree);
    const taken = [];
    ctx.textBaseline = "middle";
    ctx.textAlign = "left";
    for (const n of labels) {
      const strong = strongOf(n);
      ctx.font = `${strong ? 600 : 400} ${(strong ? 13 : 12) / k}px ${color.font}`;
      const x = n.x + n.r + 6 / k;
      const wd = ctx.measureText(n.name).width;
      const box = { x1: x, y1: n.y - 8 / k, x2: x + wd, y2: n.y + 8 / k };
      if (!strong && taken.some((t) => !(box.x2 < t.x1 || box.x1 > t.x2 || box.y2 < t.y1 || box.y1 > t.y2))) continue;
      taken.push(box);
      ctx.globalAlpha = 1;
      ctx.lineWidth = 4 / k;
      ctx.strokeStyle = color.bg;
      ctx.strokeText(n.name, x, n.y);
      ctx.fillStyle = n === sel ? color.blue : strong || sel ? color.text : color.sub;
      ctx.fillText(n.name, x, n.y);
    }
    ctx.restore();
    ctx.globalAlpha = 1;
  }

  /* ---------- 오른쪽: 에이전트가 받는 것 ---------- */

  function selectNode(node) {
    state.selected = node;
    draw();
    showPack(node && node.kind !== "module" ? node : null);
  }

  async function showPack(node) {
    const target = node ? node.name : "";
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
    const now = state.selected && state.selected.kind !== "module" ? state.selected : null;
    if (now !== node || !state.data) return;  // 그사이 다른 노드나 레포를 골랐다
    $("#pack").innerHTML = renderPack(pack, node);
  }

  function renderPack(pack, node) {
    if (!pack.available) return `<p class="empty">팩을 만들지 못했습니다.</p>`;
    const cmd = pack.cmd === "map" ? "ctxmap map" : `ctxmap focus ${pack.target}`;
    const title = node ? node.name : state.data.repo;
    const loc = node ? `<code>${esc(node.file)}:${node.line}</code>` : "레포 지도입니다. 점을 누르면 그 심볼의 팩으로 바뀝니다.";
    const kept = pack.sections.filter((s) => s.kept);
    const out = pack.sections.filter((s) => !s.kept);
    const name = (s) => SECTION[s.name] || s.name;
    const bar = kept.map((s) => `<i style="width:${(100 * s.tokens / pack.budget).toFixed(2)}%" title="${esc(name(s))} ${fmt(s.tokens)}"></i>`).join("");
    const parts = `<li><em>들어감</em>${kept.map((s) => esc(name(s)) + (s.truncated ? "(줄임)" : "")).join(" · ") || "없음"}</li>`
      + (out.length ? `<li class="out"><em>빠짐</em>${out.map((s) => `${esc(name(s))} ${fmt(s.tokens)}`).join(" · ")} — 예산을 넘어서</li>` : "");
    const r = pack.resolved;
    const note = node && r && (r.file !== node.file || r.line !== node.line)
      ? `<p class="note">이 이름으로는 <code>${esc(r.file)}:${r.line}</code>의 정의가 잡힙니다.</p>` : "";
    return `<div class="head">`
      + `<p class="what">에이전트가 <code>${esc(cmd)}</code>로 받는 것</p>`
      + `<h1 class="title">${esc(title)}</h1><p class="loc">${loc}</p>`
      + `<p class="tokens"><b>${fmt(pack.tokens)}</b><span>/ ${fmt(pack.budget)} 토큰</span></p>`
      + `<div class="meter" role="img" aria-label="예산 ${fmt(pack.budget)} 토큰 중 ${fmt(pack.tokens)}">${bar}</div>`
      + `<ul class="parts">${parts}</ul>${note}</div>`
      + `<pre class="text" tabindex="0" aria-label="팩 본문">${esc(pack.text)}</pre>`;
  }

  function center(node) {
    state.view.x = state.size.w / 2 - node.x * state.view.k;
    state.view.y = state.size.h / 2 - node.y * state.view.k;
    draw();
  }

  /* ---------- 입력 ---------- */

  function hitTest(px, py) {
    const p = toWorld(px, py);
    let best = null, bestD = Infinity;
    for (const n of state.nodes) {
      const d = Math.hypot(n.x - p.x, n.y - p.y);
      const reach = n.r + 6 / state.view.k;
      if (d <= reach && d < bestD) { best = n; bestD = d; }
    }
    return best;
  }

  function pointerPos(e) {
    const rect = canvas.getBoundingClientRect();
    return { x: e.clientX - rect.left, y: e.clientY - rect.top };
  }

  canvas.addEventListener("pointerdown", (e) => {
    if (!state.nodes.length) return;
    const p = pointerPos(e);
    const node = hitTest(p.x, p.y);
    canvas.setPointerCapture(e.pointerId);
    canvas.classList.add("dragging");
    if (node) {
      const w = toWorld(p.x, p.y);
      state.drag = { node, dx: node.x - w.x, dy: node.y - w.y, moved: 0, start: p };
      node.fixed = true;
    } else {
      state.drag = { pan: true, start: p, origin: { ...state.view }, moved: 0 };
    }
  });

  canvas.addEventListener("pointermove", (e) => {
    const p = pointerPos(e);
    if (state.drag) {
      const drag = state.drag;
      drag.moved += Math.hypot(p.x - (drag.last ? drag.last.x : drag.start.x), p.y - (drag.last ? drag.last.y : drag.start.y));
      drag.last = p;
      if (drag.node) {
        const w = toWorld(p.x, p.y);
        drag.node.x = w.x + drag.dx;
        drag.node.y = w.y + drag.dy;
        kick(0.35);
      } else {
        state.view.x = drag.origin.x + (p.x - drag.start.x);
        state.view.y = drag.origin.y + (p.y - drag.start.y);
        draw();
      }
      return;
    }
    const hit = hitTest(p.x, p.y);
    if (hit !== state.hovered) {
      state.hovered = hit;
      canvas.style.cursor = hit ? "pointer" : "grab";
      draw();
    }
  });

  canvas.addEventListener("pointerup", () => {
    const drag = state.drag;
    state.drag = null;
    canvas.classList.remove("dragging");
    if (!drag) return;
    if (drag.node) drag.node.fixed = false;
    if (drag.moved < 5) selectNode(drag.node || null);
  });

  canvas.addEventListener("pointercancel", () => {
    if (state.drag && state.drag.node) state.drag.node.fixed = false;
    state.drag = null;
    canvas.classList.remove("dragging");
  });

  canvas.addEventListener("pointerleave", () => {
    if (state.hovered) { state.hovered = null; draw(); }
  });

  canvas.addEventListener("wheel", (e) => {
    if (!state.nodes.length) return;
    e.preventDefault();
    const p = pointerPos(e);
    const before = toWorld(p.x, p.y);
    const factor = Math.exp(-e.deltaY * 0.0015);
    state.view.k = Math.min(4, Math.max(0.25, state.view.k * factor));
    state.view.x = p.x - before.x * state.view.k;
    state.view.y = p.y - before.y * state.view.k;
    draw();
  }, { passive: false });

  canvas.addEventListener("dblclick", () => fit());

  $("#q").addEventListener("input", (e) => {
    const q = e.target.value.trim().toLowerCase();
    state.matches.clear();
    state.cursor = -1;
    if (q) for (const n of state.nodes) if (n.name.toLowerCase().includes(q)) state.matches.add(n);
    if (q && state.selected) selectNode(null); else draw();
  });

  $("#q").addEventListener("keydown", (e) => {
    if (e.key !== "Enter") return;
    const hits = [...state.matches].sort((a, b) => b.degree - a.degree);
    if (!hits.length) return;
    state.cursor = (state.cursor + (e.shiftKey ? -1 : 1) + hits.length) % hits.length;  // Enter 다음, Shift+Enter 이전
    selectNode(hits[state.cursor]);
    center(hits[state.cursor]);
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { selectNode(null); e.target.blur?.(); }
    if (e.key === "/" && !["INPUT", "SELECT"].includes(document.activeElement?.tagName)) {
      e.preventDefault();
      $("#q").focus();
    }
  });

  $("#repo").addEventListener("change", (e) => load(e.target.value));

  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => { readColors(); draw(); });

  new ResizeObserver(resize).observe(canvas);

  /* ---------- 시작 ---------- */

  async function init() {
    readColors();
    resize();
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
