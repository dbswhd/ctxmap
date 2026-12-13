/* ctxmap ui — 에이전트가 받는 것을 보여 준다.
   왼쪽: 색인 그래프를 캔버스에 펼친다. 외부 라이브러리 없이 힘 기반 배치를 직접 계산하고, 노드를 클릭하면
         그 심볼의 호출자·피호출자·테스트만 남기고 나머지는 흐린다.
   오른쪽: 고른 것이 없으면 `ctxmap map` 팩, 노드를 고르면 그 `ctxmap focus` 팩(모듈 노드는 파일 팩).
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
    sim: { alpha: 0, running: false }, drag: null, notice: "",
    size: { w: 0, h: 0, dpr: 1 },
    changes: null,  // 최근 커밋 목록을 연 동안만 있다
  };
  let graphRequest = 0;
  let packRequest = 0;

  let color = null;
  const fmt = (n) => Number(n || 0).toLocaleString("ko-KR");
  const SECTION = {
    source: "소스", callers: "호출자", callees: "피호출자", tests: "테스트", history: "최근 변경", "depth-2": "2단계 이웃",
    "working tree": "작업 중 파일", "entry points": "진입점", hubs: "허브", modules: "모듈", "recent commits": "최근 커밋",
    symbols: "심볼 목록",
  };
  const isTestFile = (f) => /(^|\/)(tests?|__tests__)\/|(^|\/)test_[^/]*$|_test\.\w+$|\.(test|spec)\.\w+$/.test(f);
  // 노드 색 = 파일. 심볼이 많은 파일 8개만 제 색을 받고, 나머지 파일은 회색, 테스트 파일은 옅은 회색.
  const toneOf = (n) => n.cat >= 0 ? color.cats[n.cat] : n.cat === -2 ? color.test : color.other;
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  function readColors() {
    const cs = getComputedStyle(document.documentElement);
    const get = (name) => cs.getPropertyValue(name).trim();
    color = {
      paper: get("--bg"), ink: get("--text"), line: get("--rule"), mute: get("--sub"),
      accent: get("--blue"),
      cats: [1, 2, 3, 4, 5, 6, 7, 8].map((i) => get(`--cat-${i}`)),
      other: get("--faint"), test: get("--tone-test"),
    };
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
      `<option value="${esc(r.name)}">${esc(r.name)} · ${r.available ? `${r.symbols} 심볼` : "색인 없음"}</option>`).join("");
    select.disabled = state.repos.length === 0;
  }

  async function load(name) {
    const request = ++graphRequest;
    ++packRequest;
    state.changes = null;
    state.repo = name;
    showEmpty("불러오는 중…");
    try { localStorage.setItem("ctxmap.ui.repo", name); } catch (_) { /* 저장 못 해도 그냥 연다 */ }
    const select = $("#repo");
    if (select.value !== name) select.value = name;
    let data;
    try {
      data = await getJSON(`/api/graph?repo=${encodeURIComponent(name)}`);
    } catch (err) {
      if (request !== graphRequest) return;
      return showEmpty(`그래프를 못 읽었습니다 (${esc(err.message)}).`);
    }
    if (request !== graphRequest) return;
    state.data = data;
    if (!data.available) {
      const missing = data.reason === "missing";
      return showEmpty(missing
        ? `이 레포에는 아직 색인이 없습니다.<br><code>ctxmap map</code> 또는 <code>ctxmap index</code>를 한 번 돌리면 여기에 그래프가 그려집니다.`
        : `색인 파일을 읽지 못했습니다.<br><code>ctxmap index</code>로 다시 만들면 열립니다.`,
        missing ? "이 레포에는 색인이 없습니다." : "색인 파일을 읽지 못했습니다.");
    }
    $("#hint").hidden = true;
    state.notice = "";
    buildSim(data);
    showPack();
    presettle(240);
    fit();
  }

  function showEmpty(html, notice = "") {
    state.data = null;
    state.selected = null;
    state.hovered = null;
    state.matches.clear();
    state.drag = null;
    canvas.classList.remove("dragging");
    state.notice = notice;
    state.nodes = [];
    state.links = [];
    const hint = $("#hint");
    hint.innerHTML = html;
    hint.hidden = false;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    $("#key").hidden = true;
    $("#pack").innerHTML = notice ? `<p class="empty">${esc(notice)}</p>` : "";
  }

  /* ---------- 배치 ---------- */

  function buildSim(data) {
    const counts = new Map();
    for (const n of data.nodes) if (!isTestFile(n.file)) counts.set(n.file, (counts.get(n.file) || 0) + 1);
    const top = [...counts].sort((a, b) => b[1] - a[1]).slice(0, 8).map(([f]) => f);
    const catOf = new Map(top.map((f, i) => [f, i]));
    const maxDegree = Math.max(1, ...data.nodes.map((n) => n.degree));
    const count = data.nodes.length;
    state.nodes = data.nodes.map((n, i) => {
      // 파일별로 부챗살을 나눠 놓고 시작하면 힘이 풀기 전에도 파일끼리 뭉쳐 보인다.
      const angle = (i / Math.max(1, count)) * Math.PI * 2 * 3;
      const radius = 40 + Math.sqrt(i + 1) * 26;
      return {
        ...n, i, x: Math.cos(angle) * radius, y: Math.sin(angle) * radius, vx: 0, vy: 0,
        r: 3.2 + 11 * Math.sqrt(n.degree / maxDegree),
        cat: catOf.get(n.file) ?? (isTestFile(n.file) ? -2 : -1),
      };
    });
    state.nodes.forEach((n) => { n.tone = toneOf(n); });
    renderKey(top, data.nodes.some((n) => isTestFile(n.file)));
    state.links = data.links
      .map((l) => ({ ...l, a: state.nodes[l.source], b: state.nodes[l.target] }))
      .filter((l) => l.a && l.b);
    const byDegree = [...state.nodes].sort((a, b) => b.degree - a.degree);
    state.nodes.forEach((n) => { n.label = false; n.forced = false; });
    byDegree.slice(0, 16).forEach((n) => { n.label = true; });
    byDegree.slice(0, 4).forEach((n) => { n.forced = true; });  // 겹쳐도 이름을 남기는 허브
    state.selected = null;
    state.matches.clear();
    $("#q").value = "";
  }

  function renderKey(files, tests) {
    state.keyFiles = files; state.keyTests = tests;
    const dot = (c) => `<i style="background:${c}"></i>`;
    $("#key").innerHTML = files.map((f, i) =>
      `<li title="${esc(f)}">${dot(color.cats[i])}${esc(f.split("/").pop())}</li>`).join("")
      + (files.length ? `<li>${dot(color.other)}그 밖의 파일</li>` : "")
      + (tests ? `<li>${dot(color.test)}테스트</li>` : "");
    $("#key").hidden = !files.length;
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

  /* ---------- 화면 ---------- */

  function resize() {
    const stage = canvas.parentElement;
    const dpr = window.devicePixelRatio || 1;
    const w = Math.max(1, Math.floor(stage.clientWidth));
    const h = Math.max(1, Math.floor(stage.clientHeight));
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
    const pad = 60;
    const k = Math.min(1.6, Math.max(0.2,
      Math.min((state.size.w - pad * 2) / Math.max(1, maxX - minX), (state.size.h - pad * 2) / Math.max(1, maxY - minY))));
    state.view.k = k;
    state.view.x = state.size.w / 2 - ((minX + maxX) / 2) * k;
    state.view.y = state.size.h / 2 - ((minY + maxY) / 2) * k;
    draw();
  }

  function focusSet() {
    const sel = state.selected;
    if (!sel) return null;
    const callers = new Set(), downstream = new Set(), tests = new Set();
    for (const link of state.links) {
      if (link.kind === "tests") {
        if (link.b === sel) tests.add(link.a);
        else if (link.a === sel) tests.add(link.b);
      } else if (link.b === sel) callers.add(link.a);
      else if (link.a === sel) downstream.add(link.b);
    }
    return { callers, downstream, tests };
  }

  function draw() {
    if (!color) readColors();
    const { w, h, dpr } = state.size;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    if (!state.nodes.length) return;
    const focus = focusSet();
    ctx.save();
    ctx.translate(state.view.x, state.view.y);
    ctx.scale(state.view.k, state.view.k);
    drawLinks(focus);
    drawNodes(focus);
    ctx.restore();
  }

  function linkStyle(kind) {
    if (kind === "imports") return [1.5, 3];
    if (kind === "inherits") return [6, 3];
    if (kind === "tests") return [1, 4];
    return [];
  }

  function drawLinks(focus) {
    const zoom = state.view.k;
    const strong = zoom > 0.55 ? 1 : 0.7;
    const searching = !focus && state.matches.size > 0;
    const arrows = [];
    for (const link of state.links) {
      const near = focus && (link.a === state.selected || link.b === state.selected);
      const lit = searching && state.matches.has(link.a) && state.matches.has(link.b);
      ctx.beginPath();
      ctx.setLineDash(linkStyle(link.kind));
      ctx.lineWidth = (near ? 1.5 : 1) / zoom;
      // 선 색 = 출발(호출하는 쪽) 노드의 파일 색. 회색 파일·테스트에서 나가는 선은 회색 그대로.
      const tinted = link.a.cat >= 0;
      ctx.strokeStyle = near ? color.accent : tinted ? link.a.tone : color.line;
      ctx.globalAlpha = focus ? (near ? 0.95 : 0.16) : searching ? (lit ? 1 : 0.12) : strong * (tinted ? 0.45 : 1);
      ctx.moveTo(link.a.x, link.a.y);
      ctx.lineTo(link.b.x, link.b.y);
      ctx.stroke();
      if (near && link.kind !== "tests") arrows.push(link);
    }
    ctx.setLineDash([]);
    // 선택 주변 선에는 방향(a → b)을 단다: 호출자에서 들어오는지, 피호출자로 나가는지
    ctx.fillStyle = color.accent;
    ctx.globalAlpha = 0.95;
    const size = 6 / zoom;
    for (const { a, b } of arrows) {
      const dx = b.x - a.x, dy = b.y - a.y;
      const d = Math.hypot(dx, dy);
      if (d < b.r + size * 2) continue;
      const ux = dx / d, uy = dy / d;
      const tx = b.x - ux * (b.r + 2 / zoom), ty = b.y - uy * (b.r + 2 / zoom);
      ctx.beginPath();
      ctx.moveTo(tx, ty);
      ctx.lineTo(tx - ux * size - uy * size * 0.5, ty - uy * size + ux * size * 0.5);
      ctx.lineTo(tx - ux * size + uy * size * 0.5, ty - uy * size - ux * size * 0.5);
      ctx.closePath();
      ctx.fill();
    }
    ctx.globalAlpha = 1;
  }

  function drawNodes(focus) {
    const zoom = state.view.k;
    const taken = [];  // 겹치는 이름표는 버린다(연결이 많은 노드가 먼저 자리를 잡는다)
    const labels = [];
    const dots = state.nodes.map((n) => ({ n, x1: n.x - n.r, y1: n.y - n.r, x2: n.x + n.r, y2: n.y + n.r }));
    ctx.font = `${11 / zoom}px ui-monospace, "SF Mono", Menlo, monospace`;
    for (const n of state.nodes) {
      const isSel = n === state.selected;
      const isCaller = focus && focus.callers.has(n);
      const isDown = focus && focus.downstream.has(n);
      const isTest = focus && focus.tests.has(n);
      const linked = isSel || isCaller || isDown || isTest;
      const match = state.matches.size > 0 && state.matches.has(n);
      const dim = focus ? !(linked || match) : state.matches.size > 0 && !match;
      const base = dim ? 0.18 : 1;  // 스포트라이트·검색 밖은 흐려진다
      ctx.globalAlpha = base;

      const r = n.r;
      if (n.kind === "module") {  // 모듈은 속이 빈 고리
        ctx.beginPath();
        ctx.arc(n.x, n.y, r, 0, Math.PI * 2);
        ctx.lineWidth = 2 / zoom;
        ctx.strokeStyle = isSel ? color.accent : n.tone;
        ctx.stroke();
      } else {
        ctx.beginPath();
        ctx.arc(n.x, n.y, r, 0, Math.PI * 2);
        ctx.fillStyle = isSel || isTest ? color.accent : n.tone;
        ctx.globalAlpha = base * (isTest && !isSel ? 0.6 : 1);  // 테스트는 한 단계 옅게
        ctx.fill();
        ctx.globalAlpha = base;
      }
      if (n.modified) {  // 작업 중인 파일의 심볼은 테두리로 표시
        ctx.beginPath();
        ctx.arc(n.x, n.y, r + 3 / zoom, 0, Math.PI * 2);
        ctx.strokeStyle = color.accent;
        ctx.lineWidth = 1.4 / zoom;
        ctx.stroke();
      }
      if (n === state.hovered) {
        ctx.beginPath();
        ctx.arc(n.x, n.y, r + 2 / zoom, 0, Math.PI * 2);
        ctx.strokeStyle = color.ink;
        ctx.lineWidth = 1 / zoom;
        ctx.stroke();
      }
      const isHover = n === state.hovered;
      const showLabel = (isSel || isHover || match || n.label) && (!focus || linked || match);
      if (showLabel) labels.push({ n, isSel, isHover, alpha: base, rank: isHover || isSel ? 0 : match ? 1 : 2 });
    }
    // 노드를 다 그린 다음 이름표를 올린다(나중 노드가 앞 이름표를 덮지 않게). 호버·선택이 먼저 자리를 잡는다.
    labels.sort((p, q) => p.rank - q.rank || q.n.degree - p.n.degree);
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    const fewMatches = state.matches.size > 0 && state.matches.size <= 40;  // 일치가 적으면 겹쳐도 이름을 다 보인다
    for (const { n, isSel, isHover, alpha, rank } of labels) {
      const lx = n.x + n.r + 5 / zoom;
      const sub = isHover ? `${shortFile(n.file)}:${n.line}` : "";
      const width = Math.max(ctx.measureText(n.name).width, sub ? ctx.measureText(sub).width : 0);
      const box = { x1: lx, y1: n.y - 6.5 / zoom, x2: lx + width, y2: n.y + (sub ? 19.5 : 6.5) / zoom };
      const hits = (t) => !(box.x2 < t.x1 || box.x1 > t.x2 || box.y2 < t.y1 || box.y1 > t.y2);
      const few = fewMatches && rank === 1;  // 검색 일치가 적으면 겹쳐도 이름을 다 보인다
      if (!isSel && !isHover && !few && taken.some(hits)) continue;  // 그 밖에는 이름표끼리 허브라도 겹치지 않는다
      const crowded = dots.some((d) => d.n !== n && hits(d));
      if (crowded && !n.forced && !isSel && !isHover && !few) continue;
      taken.push(box);
      ctx.globalAlpha = alpha;
      ctx.lineWidth = 3 / zoom;
      ctx.strokeStyle = color.paper;
      ctx.strokeText(n.name, lx, n.y);
      ctx.fillStyle = isSel ? color.accent : color.ink;
      ctx.fillText(n.name, lx, n.y);
      if (sub) {
        const sy = n.y + 13 / zoom;
        ctx.strokeText(sub, lx, sy);
        ctx.fillStyle = color.mute;
        ctx.fillText(sub, lx, sy);
      }
    }
    ctx.globalAlpha = 1;
  }

  /* ---------- 선택·팩 ---------- */

  function selectNode(node) {
    state.selected = node;
    if (node) state.matches.clear();
    showPack();
    draw();
  }

  function shortFile(path) {
    const parts = String(path).split("/");
    return parts.length > 1 ? `…/${parts.slice(-2).join("/")}` : path;
  }

  async function showPack() {
    if (!state.data) {
      if (state.changes) $("#pack").innerHTML = renderChanges(state.changes);
      return;
    }
    const request = ++packRequest;
    const node = state.selected;
    if (!node && state.changes) { $("#pack").innerHTML = renderChanges(state.changes); return; }
    // 모듈 노드는 그 파일의 팩, 심볼 노드는 그 심볼의 팩, 고른 것이 없으면 레포 지도
    const target = !node ? "" : node.kind === "module" ? node.file : node.name;
    const panel = $("#pack");
    panel.innerHTML = '<p class="empty">불러오는 중…</p>';
    let pack;
    try {
      pack = await getJSON(`/api/pack?repo=${encodeURIComponent(state.repo)}&target=${encodeURIComponent(target)}`);
    } catch (err) {
      pack = { available: false };
    }
    if (request !== packRequest) return;
    panel.innerHTML = (state.changes ? (state.changes.available ? impact(node) : `<p class="back"><button type="button" data-back>← 변경 목록</button></p>`) : "") + renderPack(pack, node);
  }

  /* ---------- 최근 커밋 ---------- */

  const CHANGE = { changed: "바뀜", added: "새로 생김", removed: "삭제 또는 이름 변경" };
  const NOTE = {
    unsupported: "지원 밖 파일입니다. 심볼과 영향을 판단하지 않았습니다.",
    unreadable: "내용을 읽지 못했습니다. 영향을 판단하지 않았습니다.",
    stale: "색인이 HEAD의 내용과 다릅니다. 호출자를 잇지 않았습니다.",
    "no-index": "색인이 없어 호출자를 잇지 않았습니다.",
  };

  /* 파일:행. 로컬 파일이 그 커밋과 같고 origin에 그 커밋이 있을 때만 고정 SHA 링크 */
  function source(path, line, sha, label) {
    const c = state.changes;
    const text = `<code>${esc(label || path)}:${line}</code>`;
    if (!sha || !c?.web || (sha === c.head && c.stale.includes(path))) return text;
    const url = `${c.web}/blob/${sha}/${(c.prefix + path).split("/").map(encodeURIComponent).join("/")}#L${line}`;
    return `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${text}</a>`;
  }

  function renderChanges(c) {
    if (!c.available) {
      const why = c.reason === "no-base" ? "기준(첫 부모) 커밋이 로컬에 없어 비교하지 않았습니다." : "git 기록을 읽지 못했습니다.";
      return `<p class="empty">${why}</p>`;
    }
    const files = c.files.map((f) => {
      const rows = f.symbols.map((s) => {
        const removed = s.change === "removed";
        const path = removed ? f.old_path || f.path : f.path;
        const name = s.id == null ? `<b>${esc(s.qualname)}</b>`
          : `<button type="button" data-sym="${s.id}">${esc(s.qualname)}</button>`;
        const why = removed ? "지금 색인의 노드에 잇지 않습니다. 남은 호출자가 있는지는 확인하지 않았습니다."
          : s.id == null && !f.note ? "색인에서 같은 정의를 찾지 못했습니다." : "";
        return `<li>${name} <span>${CHANGE[s.change]}</span><br>${source(path, s.line, removed ? c.base : c.head)}`
          + (why ? `<p>${why}</p>` : "") + `</li>`;
      }).join("");
      const notes = [NOTE[f.note], f.outside ? "심볼 밖의 줄도 바뀌었습니다(import·상수 등). 그 영향은 판단하지 않았습니다." : "",
        !f.note && !rows && !f.outside ? "바뀐 심볼을 찾지 못했습니다. 영향이 없다는 뜻은 아닙니다." : ""]
        .filter(Boolean).map((t) => `<p>${t}</p>`).join("");
      return `<section><h2>${esc(f.old_path ? `${f.old_path} → ${f.path}` : f.path)} <span>${esc(f.status)}</span></h2>${notes}<ul>${rows}</ul></section>`;
    }).join("");
    return `<div class="head"><p class="what">최근 커밋 한 건</p><h1 class="title">${esc(c.subject)}</h1>`
      + `<p class="loc">HEAD <code title="${c.head}">${c.head.slice(0, 10)}</code> · 기준 `
      + (c.base ? `<code title="${c.base}">${c.base.slice(0, 10)}</code> (첫 부모)` : "없음 (첫 커밋, 빈 트리와 비교)") + `</p>`
      + (c.unpushed ? `<p class="why">origin에 올라간 커밋인지 로컬 기록에서 확인되지 않아 링크를 달지 않았습니다.</p>` : "")
      + (c.stale.length ? `<p class="why">색인 또는 작업 트리가 HEAD와 다른 파일 ${fmt(c.stale.length)}개: 호출자·테스트 목록이 그만큼 어긋날 수 있습니다.</p>` : "")
      + (c.total_files > c.files.length ? `<p class="why">파일 ${fmt(c.total_files)}개 중 ${fmt(c.files.length)}개만 살폈습니다.</p>` : "")
      + `</div><div class="changes">${files || '<p class="empty">바뀐 파일이 없습니다.</p>'}</div>`;
  }

  function impact(node) {
    const back = `<p class="back"><button type="button" data-back>← 변경 목록</button></p>`;
    if (!node) return back;
    const list = (title, rows, total) => `<h2>${title} ${fmt(total)}</h2>` + (rows.length
      ? `<ul>${rows.map((r) => `<li><b>${esc(r.name)}</b><br>${source(r.file, r.line, state.changes.head)}</li>`).join("")}</ul>`
      : `<p>연결된 것을 찾지 못했습니다. 없다는 뜻은 아닙니다.</p>`)
      + (total > rows.length ? `<p>외 ${fmt(total - rows.length)}개</p>` : "");
    const callers = node.callers.filter((r) => !isTestFile(r.file));
    return back + `<div class="changes"><p>${source(node.file, node.line, state.changes.head)}</p>`
      + `<p>아래 연결은 이름으로 추정한 것입니다. 변경된 줄과 위치만 git에서 확인한 사실입니다.</p>`
      + list("호출자", callers, node.caller_count - (node.callers.length - callers.length)) + list("관련 테스트", node.tests, node.test_count) + `</div>`;
  }

  async function openChanges() {
    if (!state.repo) return;
    if (state.changes) {
      state.changes = null;
      if (!state.data) {
        $("#pack").innerHTML = state.notice ? `<p class="empty">${esc(state.notice)}</p>` : "";
        return;
      }
      return selectNode(null);  // 다시 누르면 레포 지도로
    }
    const request = ++packRequest;
    const repo = encodeURIComponent(state.repo);
    state.selected = null;
    state.matches.clear();
    $("#pack").innerHTML = '<p class="empty">불러오는 중…</p>';
    let found, data;
    try {
      found = await getJSON(`/api/pack?repo=${repo}&view=changes`);
      const ids = (found.files || []).flatMap((f) => f.symbols).map((s) => s.id).filter((id) => id != null);
      // 처음 그래프는 허브 위주라 변경 심볼이 빠져 있을 수 있다: 그것들을 꼭 싣고 다시 받는다
      if (ids.length) data = await getJSON(`/api/graph?repo=${repo}&pin=${ids.join(",")}`);
    } catch (err) {
      found = { available: false };
    }
    if (request !== packRequest) return;
    state.changes = found;
    if (data && data.available) {
      state.data = data;
      buildSim(data);
      presettle(240);
      fit();
    }
    showPack();
    draw();
  }

  function renderPack(pack, node) {
    if (!pack.available) return `<p class="empty">팩을 만들지 못했습니다.</p>`;
    const cmd = pack.cmd === "map" ? "ctxmap map" : `ctxmap focus ${pack.target}`;
    const isFile = node && node.kind === "module";
    const title = !node ? state.data.repo : isFile ? node.file.split("/").pop() : node.name;
    const loc = !node ? "레포 지도입니다. 노드를 누르면 그 심볼의 팩으로 바뀝니다."
      : isFile ? `<code>${esc(node.file)}</code>` : `<code>${esc(node.file)}:${node.line}</code>`;
    const kept = pack.sections.filter((s) => s.kept);
    const bar = kept.map((s) => `<i style="width:${(100 * s.tokens / pack.budget).toFixed(2)}%"></i>`).join("");
    const name = (s) => SECTION[s.name] || s.name;
    const rows = pack.sections.map((s) => s.kept
      ? `<details class="sec"><summary><span>${esc(name(s))}${s.truncated ? " (줄임)" : ""}</span><span>${fmt(s.tokens)}</span></summary><pre>${esc(s.text)}</pre></details>`
      : `<div class="sec out"><span>${esc(name(s))}</span><span>${fmt(s.tokens)} · 빠짐</span></div>`).join("");
    const dropped = pack.sections.some((s) => !s.kept);
    const r = pack.resolved;
    const note = node && !isFile && r && (r.file !== node.file || r.line !== node.line)
      ? `<p class="note">이 이름으로는 <code>${esc(r.file)}:${r.line}</code>의 정의가 잡힙니다.</p>` : "";
    return `<div class="head">`
      + `<p class="what">에이전트가 <code>${esc(cmd)}</code>로 받는 것</p>`
      + `<h1 class="title">${esc(title)}</h1><p class="loc">${loc}</p>`
      + `<p class="tokens"><b>${fmt(pack.tokens)}</b><span>/ ${fmt(pack.budget)} 토큰</span></p>`
      + `<div class="meter" role="img" aria-label="예산 ${fmt(pack.budget)} 토큰 중 ${fmt(pack.tokens)}">${bar}</div>`
      + (dropped ? `<p class="why">예산을 넘는 첫 섹션부터 아래는 빠집니다.</p>` : "")
      + note + `</div>`
      + (isFile ? fileSymbols(node.file) : "")
      + `<div class="secs">${rows}</div>`;
  }

  function fileSymbols(file) {
    const list = state.nodes.filter((n) => n.file === file && n.kind !== "module")
      .sort((a, b) => b.degree - a.degree).slice(0, 16);
    if (!list.length) return "";
    return `<div class="syms"><p>심볼</p>${list.map((n) =>
      `<button type="button" data-node="${n.i}">${esc(n.name)}</button>`).join("")}</div>`;
  }

  $("#recent").addEventListener("click", openChanges);

  $("#pack").addEventListener("click", (e) => {
    if (e.target.closest("button[data-back]")) return selectNode(null);
    const sym = e.target.closest("button[data-sym]");
    if (sym) {
      const found = state.nodes.find((n) => n.id === Number(sym.dataset.sym));
      if (found) { selectNode(found); center(found); }
      else sym.insertAdjacentHTML("afterend", " <span>그래프에 싣지 못했습니다.</span>");
      return;
    }
    const btn = e.target.closest("button[data-node]");
    const node = btn && state.nodes[Number(btn.dataset.node)];
    if (!node) return;
    selectNode(node);
    center(node);
  });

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

  canvas.addEventListener("pointerup", (e) => {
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
    if (q) {
      for (const n of state.nodes) {
        if (n.name.toLowerCase().includes(q) || n.file.toLowerCase().includes(q)) state.matches.add(n);
      }
      if (state.selected) { state.selected = null; showPack(); }  // 검색이 스포트라이트를 대신한다
    }
    state.cursor = -1;
    draw();
  });

  $("#q").addEventListener("keydown", (e) => {
    if (e.key !== "Enter") return;
    const hits = [...state.matches].sort((a, b) => b.degree - a.degree);
    if (!hits.length) return;
    state.cursor = (state.cursor + (e.shiftKey ? -1 : 1) + hits.length) % hits.length;  // Enter 다음, Shift+Enter 이전
    const node = hits[state.cursor];
    state.selected = node;
    showPack();
    center(node);
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { selectNode(null); e.target.blur?.(); }
    if (e.key === "/" && !["INPUT", "SELECT"].includes(document.activeElement?.tagName)) {
      e.preventDefault();
      $("#q").focus();
    }
  });

  $("#repo").addEventListener("change", (e) => load(e.target.value));

  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    readColors();
    for (const n of state.nodes) n.tone = toneOf(n);
    renderKey(state.keyFiles || [], state.keyTests);
    draw();
  });

  new ResizeObserver(resize).observe(canvas.parentElement);

  /* ---------- 시작 ---------- */

  async function init() {
    readColors();
    resize();
    let data;
    try {
      data = await getJSON("/api/repos");
    } catch (err) {
      return showEmpty(`레포 목록을 못 읽었습니다 (${esc(err.message)}).`);
    }
    state.repos = data.repos || [];
    fillRepos();
    if (!state.repos.length) {
      return showEmpty("색인이 있는 레포가 없습니다.<br>레포 루트에서 <code>ctxmap map</code>을 한 번 돌린 뒤 다시 열면 여기에 나타납니다.");
    }
    const param = new URLSearchParams(location.search).get("repo");
    let last = null;
    try { last = localStorage.getItem("ctxmap.ui.repo"); } catch (_) { /* 무시 */ }
    const known = state.repos.find((r) => r.name === param) || state.repos.find((r) => r.name === last);
    const pick = (known || state.repos.find((r) => r.available) || state.repos[0]).name;
    load(pick);
  }

  // Safari는 defer 스크립트를 CSS보다 먼저 돌릴 수 있다: 색 변수를 읽으려면 load를 기다려야 한다
  window.addEventListener("load", init);
})();
