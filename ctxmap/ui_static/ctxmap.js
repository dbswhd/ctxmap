/* ctxmap ui — 에이전트가 받는 것을 보여 준다.
   왼쪽: 색인 그래프를 캔버스에 펼친다. 외부 라이브러리 없이 힘 기반 배치를 직접 계산하고, 노드를 클릭하면
         그 심볼과 직접 연결된 노드를 강조한다.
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
    fitScale: 1, view: { x: 0, y: 0, k: 1 },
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
    source: "소스", callers: "호출자", callees: "호출 대상", tests: "테스트", history: "최근 변경", "depth-2": "2단계 호출",
    "working tree": "작업 중 파일", "entry points": "진입점", hubs: "허브", modules: "모듈", "recent commits": "최근 커밋",
    symbols: "심볼 목록",
  };
  const isTestFile = (f) => /(^|\/)(tests?|__tests__)\/|(^|\/)test_[^/]*$|_test\.\w+$|\.(test|spec)\.\w+$/.test(f);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  function readColors() {
    const cs = getComputedStyle(document.documentElement);
    const get = (name) => cs.getPropertyValue(name).trim();
    color = {
      paper: get("--bg"), ink: get("--text"), mute: get("--sub"), accent: get("--blue"),
      node: get("--graph-node"), hub: get("--graph-hub"), line: get("--graph-link"),
      label: get("--graph-label"),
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
      `<option value="${esc(r.name)}">${esc(r.name)}${r.available ? "" : " · 색인 없음"}</option>`).join("");
    select.disabled = state.repos.length === 0;
  }

  async function load(name) {
    const request = ++graphRequest;
    ++packRequest;
    miniObserver.disconnect();
    state.changes = null;
    state.repo = name;
    $("#recent").setAttribute("aria-pressed", "false");
    clearSearch();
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
    state.fitScale = 1;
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
    $("#pack").innerHTML = notice ? `<p class="empty">${esc(notice)}</p>` : "";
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
        r: 3.2 + 11 * Math.sqrt(n.degree / maxDegree),
      };
    });
    state.links = data.links
      .map((l) => ({ ...l, a: state.nodes[l.source], b: state.nodes[l.target] }))
      .filter((l) => l.a && l.b);
    const byDegree = [...state.nodes].sort((a, b) => b.degree - a.degree);
    byDegree.slice(0, 16).forEach((n) => { n.label = true; });
    state.selected = null;
    state.matches.clear();
    $("#q").value = "";
  }

  function tick() {
    const nodes = state.nodes;
    const alpha = state.sim.alpha;
    const aspect = Math.max(0.55, Math.min(1.8, state.size.w / (state.size.h || 1)));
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
      n.vx -= n.x * 0.0009 * alpha / aspect;
      n.vy -= n.y * 0.0009 * alpha * aspect;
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
    const previous = state.size;
    state.size = { w, h, dpr };
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    if (state.nodes.length && (previous.w !== w || previous.h !== h)) {
      if (state.view.k === state.fitScale) return fit();
      state.view.x += (w - previous.w) / 2;
      state.view.y += (h - previous.h) / 2;
    }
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
    const pad = Math.min(35, state.size.w / 8, state.size.h / 8);
    const k = Math.min(1.6, Math.max(0.02,
      Math.min((state.size.w - pad * 2) / Math.max(1, maxX - minX), (state.size.h - pad * 2) / Math.max(1, maxY - minY))));
    state.fitScale = k;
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
    $("#scale").textContent = Math.round(100 * state.view.k / state.fitScale) + "%";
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
    const searching = !focus && state.matches.size > 0;
    const arrows = [];
    for (const link of state.links) {
      const near = focus && (link.a === state.selected || link.b === state.selected);
      const lit = searching && state.matches.has(link.a) && state.matches.has(link.b);
      ctx.beginPath();
      ctx.setLineDash(linkStyle(link.kind));
      ctx.lineWidth = (near ? 1.5 : 1) / zoom;
      ctx.strokeStyle = near || lit ? color.accent : color.line;
      ctx.globalAlpha = near ? 0.72 : searching && !lit ? 0.38 : 0.85;
      ctx.moveTo(link.a.x, link.a.y);
      ctx.lineTo(link.b.x, link.b.y);
      ctx.stroke();
      if (near && link.kind !== "tests") arrows.push(link);
    }
    ctx.setLineDash([]);
    // 선택 주변 선에는 방향(a → b)을 단다: 호출자에서 들어오는지, 피호출자로 나가는지
    ctx.fillStyle = color.accent;
    ctx.globalAlpha = 0.95;
    const size = 4 / zoom;
    for (const { a, b } of arrows) {
      const dx = b.x - a.x, dy = b.y - a.y;
      const d = Math.hypot(dx, dy);
      const tip = nodeRadius(b) + (b === state.selected ? 5 : 1) / zoom;
      if (d < tip + size * 2) continue;
      const ux = dx / d, uy = dy / d;
      const tx = b.x - ux * tip, ty = b.y - uy * tip;
      ctx.beginPath();
      ctx.moveTo(tx, ty);
      ctx.lineTo(tx - ux * size - uy * size * 0.5, ty - uy * size + ux * size * 0.5);
      ctx.lineTo(tx - ux * size + uy * size * 0.5, ty - uy * size - ux * size * 0.5);
      ctx.closePath();
      ctx.fill();
    }
    ctx.globalAlpha = 1;
  }

  // 작은 화면에서도 점과 선택 고리를 구별할 수 있도록 최소 반지름을 보장한다.
  function nodeRadius(n) {
    const density = Math.min(1, state.size.h / 520);
    const min = n === state.selected ? 9 : (2.4 + Math.min(n.degree, 17) * 0.29) * density;
    return Math.max(n.r, min / state.view.k);
  }

  function drawNodes(focus) {
    const { k, x, y } = state.view;
    const dots = [], labels = [];
    const order = focus ? state.nodes.filter(n => n !== state.selected).concat(state.selected) : state.nodes;
    for (const n of order) {
      const selected = n === state.selected, hover = n === state.hovered;
      const linked = focus && (focus.callers.has(n) || focus.downstream.has(n) || focus.tests.has(n));
      const match = !focus && state.matches.has(n);
      const active = selected || linked || match || hover;
      const r = nodeRadius(n);
      const tone = active ? color.accent : n.degree >= 6 ? color.hub : color.node;
      ctx.globalAlpha = !focus && state.matches.size && !active ? 0.45 : 1;
      ctx.beginPath();
      ctx.arc(n.x, n.y, r, 0, Math.PI * 2);
      ctx.fillStyle = n.kind === "module" ? color.paper : tone;
      ctx.fill();
      ctx.lineWidth = (n.kind === "module" ? 2 : 1.2) / k;
      ctx.strokeStyle = n.kind === "module" ? tone : color.paper;
      ctx.stroke();
      if (selected || hover || (!focus && n.modified)) {
        ctx.beginPath();
        ctx.arc(n.x, n.y, r + 3 / k, 0, Math.PI * 2);
        ctx.strokeStyle = selected || n.modified ? color.accent : color.ink;
        ctx.lineWidth = (selected ? 2 : 1.3) / k;
        ctx.stroke();
      }
      const dot = { n, x: x + n.x * k, y: y + n.y * k, r: r * k + 2 };
      dots.push(dot);
      if (active || (n.label && (focus || !state.matches.size))) {
        labels.push({ ...dot, selected, hover, active, rank: selected ? 0 : hover ? 1 : match ? 2 : linked ? 3 : 4 });
      }
    }
    ctx.globalAlpha = 1;
    // 이름표는 화면 좌표로 배치해 확대해도 글자 크기와 여백이 일정하게 유지된다.
    ctx.setTransform(state.size.dpr, 0, 0, state.size.dpr, 0, 0);
    labels.sort((a, b) => a.rank - b.rank || b.n.degree - a.n.degree);
    const taken = dots.filter((d) => d.n === state.selected).map((d) => ({
      x: d.x, y: d.y, w: d.r * 2, h: d.r * 2,
    }));
    let neighbors = 0;
    const limit = Math.max(4, Math.min(16, Math.round(state.size.w * state.size.h / 35000)));
    ctx.textBaseline = "middle";
    ctx.textAlign = "center";
    ctx.lineJoin = "round";
    for (const label of labels) {
      const { n, selected, hover, active, x, y, r } = label;
      if (label.rank === 3 && neighbors >= Math.ceil(limit / 2)) continue;
      if (label.rank >= 3 && taken.length >= limit) break;
      const sub = hover ? `${shortFile(n.file)}:${n.line}` : "";
      ctx.font = '12px system-ui, sans-serif';
      const subWidth = sub ? ctx.measureText(sub).width : 0;
      ctx.font = `${selected ? 650 : 500} 14px system-ui, sans-serif`;
      const cap = selected || hover ? state.size.w - 56 : Math.min(190, state.size.w * .4);
      let labelText = n.name;
      if (ctx.measureText(labelText).width > cap) {
        labelText = labelText.slice(0, 60);
        while (labelText && ctx.measureText(labelText + "…").width > cap) labelText = labelText.slice(0, -1);
        labelText += "…";
      }
      const w = Math.max(subWidth, ctx.measureText(labelText).width) + (selected ? 24 : 8);
      const h = (selected ? 28 : 20) + (sub ? 16 : 0);
      const dx = w / 2 + r + 2, dy = h / 2 + r + 2;
      const choices = [[0, dy], [0, -dy], [dx, 0], [-dx, 0]];
      if (selected || hover) choices.unshift([-w / 2 - r, -dy], [w / 2 + r, -dy]);
      let best, score = Infinity;
      for (const [ox, oy] of choices) {
        const cx = x + ox, cy = y + oy;
        if (cx - w / 2 < 0 || cx + w / 2 > state.size.w || cy - h / 2 < 0 || cy + h / 2 > state.size.h) continue;
        if (taken.some((t) => Math.abs(cx - t.x) < (w + t.w) / 2 && Math.abs(cy - t.y) < (h + t.h) / 2)) continue;
        const hits = dots.filter((d) => d.n !== n && Math.abs(cx - d.x) < w / 2 + d.r && Math.abs(cy - d.y) < h / 2 + d.r).length;
        if (hits < score) { score = hits; best = { x: cx, y: cy, w, h }; }
        if (!hits) break;
      }
      if (!best) continue;
      if (label.rank === 3) neighbors++;
      taken.push(best);
      const top = best.y - (sub ? 8 : 0);
      if (selected) {
        ctx.beginPath();
        ctx.roundRect(best.x - w / 2, best.y - h / 2, w, h, 4);
        ctx.fillStyle = color.accent;
        ctx.fill();
      } else {
        ctx.lineWidth = 4;
        ctx.strokeStyle = color.paper;
        ctx.strokeText(labelText, best.x, top);
      }
      ctx.fillStyle = selected ? "#fff" : active ? color.accent : color.label;
      ctx.fillText(labelText, best.x, top);
      if (sub) {
        ctx.font = '12px system-ui, sans-serif';
        if (!selected) ctx.strokeText(sub, best.x, top + 16);
        ctx.fillStyle = selected ? "#fff" : color.mute;
        ctx.fillText(sub, best.x, top + 16);
      }
    }
  }

  /* ---------- 선택·팩 ---------- */

  function selectNode(node) {
    state.selected = node;
    clearSearch();
    showPack();
    draw();
  }

  function shortFile(path) {
    const parts = String(path).split("/");
    return parts.length > 1 ? `…/${parts.slice(-2).join("/")}` : path;
  }

  const miniObserver = new ResizeObserver(() => $(".code")?.onscroll?.());

  async function showPack(budget) {
    miniObserver.disconnect();
    $("#pack").scrollTop = 0;
    $("#recent").setAttribute("aria-pressed", String(!!state.changes));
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
      pack = await getJSON(`/api/pack?repo=${encodeURIComponent(state.repo)}&target=${encodeURIComponent(target)}${budget ? "&budget=" + budget : ""}`);
    } catch (err) {
      pack = { available: false };
    }
    if (request !== packRequest) return;
    panel.innerHTML = (state.changes ? (state.changes.available ? impact(node) : `<p class="back"><button type="button" data-back>← 변경 목록</button></p>`) : "") + renderPack(pack, node);
    if (!pack.available) return;
    $(".copy").onclick = e => copyPack(e.currentTarget, pack.text);
    if (pack.retry_budget) $(".retry button").onclick = () => showPack(pack.retry_budget);
    if (pack.minimap) bindMinimap(pack.minimap);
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
    miniObserver.disconnect();
    $("#pack").scrollTop = 0;
    if (state.changes) {
      state.changes = null;
      $("#recent").setAttribute("aria-pressed", "false");
      if (!state.data) {
        $("#pack").innerHTML = state.notice ? `<p class="empty">${esc(state.notice)}</p>` : "";
        return;
      }
      return selectNode(null);  // 다시 누르면 레포 지도로
    }
    const request = ++packRequest;
    const repo = encodeURIComponent(state.repo);
    state.selected = null;
    clearSearch();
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

  const icon = (name) => `<svg class="icon" aria-hidden="true"><use href="#i-${name}"/></svg>`;

  // Highlight only after splitting into tokens. Repository strings never become markup.
  function highlight(line) {
    const token = /("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|#.*|\/\/.*|\b\w+\b)/g;
    return line.split(token).map((word, i, parts) => {
      if (!(i % 2)) return esc(word);
      let kind;
      if (/^(#|\/\/)/.test(word)) kind = "comment";
      else if (/^['"]/.test(word)) kind = "string";
      else if (/^(def|async|await|function|func|class|return|if|elif|else|try|except|import|from|const|let|var|in|for|while|None|True|False|null|true|false|\d+)$/.test(word)) kind = "keyword";
      else if (/^\s*\(/.test(parts[i + 1])) kind = "call";
      else if (/^([A-Z]\w*|int|str|bool|dict|list|float|string|number)$/.test(word)) kind = "type";
      return kind ? `<span class="${kind}">${esc(word)}</span>` : esc(word);
    }).join("");
  }

  function renderSource(section, map) {
    const lines = section.text.split("\n").map(line => /^\s*(\d+)\| ?(.*)$/.exec(line)).filter(Boolean);
    if (!lines.length || !map.rows.length) return null;
    const total = map.end - map.start + 1;
    const definition = lines.find(([, , line]) => !line.trimStart().startsWith("@"));
    const code = lines.map(([, number, line]) =>
      `<div class="${number === definition?.[1] ? "definition" : ""}"><i>${number}</i>${highlight(line)}</div>`).join("");
    const missing = total - lines.length;
    const firstMissing = Number(lines.at(-1)[1]) + 1;
    const range = firstMissing + missing === map.end + 1 ? `${firstMissing}–${map.end}행 · ` : "";
    return `<div class="source-head" title="${fmt(section.tokens)} 토큰">소스 코드<small>${fmt(total)}줄 중 <b>${fmt(lines.length)}줄 포함</b></small></div>
      <div class="editor"><div class="code" tabindex="0" aria-label="팩에 포함된 코드">${code}</div>
      <canvas class="minimap" aria-label="파란색은 포함된 행, 회색은 제외된 행"></canvas></div>
      ${missing > 0 ? `<div class="cut">${range}${fmt(missing)}줄 생략</div>` : ""}`;
  }

  function bindMinimap(map) {
    const mini = $(".minimap");
    if (!mini) return;
    const code = $(".code");
    const lineHeight = parseFloat(getComputedStyle(code).lineHeight);
    const rows = map.rows;
    const included = number => map.included.some(([a, b]) => number >= a && number <= b);
    mini.title = `${map.start}–${map.start + rows.length - 1}행 · 파란색은 팩에 포함된 코드`;
    const paint = () => {
      const w = mini.width = mini.clientWidth * devicePixelRatio;
      const h = mini.height = mini.clientHeight * devicePixelRatio;
      const c = mini.getContext("2d");
      const step = h / rows.length;
      const visible = code.clientHeight / lineHeight;
      const first = Math.floor(code.scrollTop / lineHeight);
      const start = Number(code.children[first]?.firstElementChild.textContent) - map.start;
      c.fillStyle = "#dce8ff";
      c.fillRect(0, start * step, w, visible * step);
      rows.forEach(([indent, width], i) => {
        const kept = included(map.start + i);
        c.fillStyle = kept ? "#5484db" : "#b5c0ce";
        if (width) c.fillRect(w * (5 + indent) / 110, i * step, width * w / 110, Math.min(4, Math.max(1, step * .64)));
        if (i && kept !== included(map.start + i - 1)) {
          c.fillStyle = color.accent;
          for (let x = 0; x < w; x += 9) c.fillRect(x, i * step, 5, 2);
        }
      });
    };
    const seek = e => {
      const line = map.start + Math.floor((e.clientY - mini.getBoundingClientRect().top) / mini.clientHeight * rows.length);
      const index = [...code.children].findIndex(row => Number(row.firstElementChild.textContent) >= line);
      code.scrollTop = index < 0 ? code.scrollHeight : index * lineHeight - code.clientHeight / 2;
    };
    mini.onpointerdown = e => { mini.setPointerCapture(e.pointerId); seek(e); };
    mini.onpointermove = e => { if (mini.hasPointerCapture(e.pointerId)) seek(e); };
    code.onscroll = paint;
    miniObserver.observe(mini);
    paint();
  }

  function sectionBody(section) {
    if (section.name === "entry points") {
      const lines = section.text.split("\n").slice(1).filter(line => line.trim());
      if (lines.length) return `<ul class="entries">${lines.map(line => {
        const parts = line.trim().split(/\s{2,}/);
        return `<li><code>${esc(parts[0])}</code><div>${highlight(parts.slice(1).join(" "))}</div></li>`;
      }).join("")}</ul>`;
    }
    return `<pre>${esc(section.text)}</pre>`;
  }

  function renderPack(pack, node) {
    if (!pack.available) return '<p class="empty">팩을 만들지 못했습니다.</p>';
    const file = node?.kind === "module";
    const title = !node ? state.data.repo : file ? node.file.split("/").pop() : node.name;
    const r = pack.resolved;
    const map = pack.minimap;
    const loc = !node ? "저장소 지도" : file ? node.file :
      `${r?.file || node.file}  ${map ? map.start + "–" + map.end : r?.line || node.line}`;
    const mismatch = r && (r.file !== node?.file || r.line !== node?.line);
    const name = s => SECTION[s.name] || s.name;
    const kept = pack.sections.filter(s => s.kept);
    const dropped = pack.sections.filter(s => !s.kept);
    const rows = kept.map((s, index) => {
      if (s.name === "source" && map) {
        const source = renderSource(s, map);
        if (source) return source;
      }
      const count = s.text.match(/^### /gm)?.length;
      const locations = s.truncated && count && !s.text.includes("\n```");
      const info = locations ? "위치만 포함" : `${s.truncated ? "일부 포함 · " : ""}${fmt(s.tokens)} 토큰`;
      return `<details class="sec" ${index === 0 ? "open" : ""}>
        <summary title="${fmt(s.tokens)} 토큰">${esc(name(s))} <span>${count || ""}</span><small>${info}</small>${icon("next")}</summary>
        ${sectionBody(s)}</details>`;
    }).join("");
    const omitted = dropped.map(s => esc(name(s))).join(", ");
    return `<div class="head"><div class="heading"><div><p class="loc">${icon("file")}${esc(loc)}</p>
        <h1 class="title">${esc(title)}</h1></div><button class="copy" type="button">${icon("copy")}팩 복사</button></div>
        <div class="tokens">에이전트에 전달할 팩<b>${fmt(pack.tokens)}</b><small>/ ${fmt(pack.budget)} 토큰</small></div>
        <meter min="0" max="${pack.budget}" value="${pack.tokens}" aria-label="토큰 사용량"></meter>
        ${mismatch ? '<p class="note">같은 이름의 다른 정의가 선택됐습니다. 위 경로를 확인하세요.</p>' : ""}
        ${!node ? '<p class="note">그래프에서 심볼을 선택하면 해당 코드와 호출 관계를 볼 수 있어요.</p>' : ""}</div>
      ${file ? fileSymbols(node.file) : ""}
      <div class="secs">${rows}
      ${omitted ? `<div class="omitted" title="${esc(dropped.map(s => name(s) + " " + fmt(s.tokens) + " 토큰").join(", "))}">토큰 한도로 ${omitted} 제외</div>` : ""}</div>
      ${pack.retry_budget ? `<div class="retry"><button type="button">${fmt(pack.retry_budget)} 토큰으로 다시 보기　→</button></div>` : ""}`;
  }

  async function copyPack(button, text) {
    const label = button.innerHTML;
    button.disabled = true;
    try {
      await navigator.clipboard.writeText(text);
      button.textContent = "복사됨";
    } catch {
      // Private HTTP viewers may not have access to the Clipboard API.
      const area = document.createElement("textarea");
      area.className = "manual";
      area.readOnly = true;
      area.setAttribute("aria-label", "팩 원문을 선택했습니다. 복사 단축키를 누르세요");
      area.value = text;
      button.closest(".head").append(area);
      area.select();
      area.onblur = () => area.remove();
      button.textContent = "직접 복사";
    }
    setTimeout(() => { button.innerHTML = label; button.disabled = false; }, 1600);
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
    // Don't move the entire graph when the result is already in view.
    const x = state.view.x + node.x * state.view.k, y = state.view.y + node.y * state.view.k;
    if (x > 35 && x < state.size.w - 35 && y > 35 && y < state.size.h - 35) return draw();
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
      const reach = nodeRadius(n) + 6 / state.view.k;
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
    zoomAt(pointerPos(e), Math.exp(-e.deltaY * 0.0015));
  }, { passive: false });

  function zoomAt(p, factor) {
    const before = toWorld(p.x, p.y);
    state.view.k = Math.min(4, Math.max(Math.min(.25, state.fitScale / 2), state.view.k * factor));
    state.view.x = p.x - before.x * state.view.k;
    state.view.y = p.y - before.y * state.view.k;
    draw();
  }

  for (const [id, factor] of [["#in", 1.25], ["#out", 0.8]]) {
    $(id).onclick = () => zoomAt({ x: state.size.w / 2, y: state.size.h / 2 }, factor);
  }
  $("#fit").onclick = fit;

  function clearSearch() {
    $("#q").value = "";
    $("#match").textContent = "/";
    state.matches.clear();
    state.cursor = -1;
  }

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
    $("#match").textContent = q ? fmt(state.matches.size) : "/";
    draw();
  });

  $("#q").addEventListener("keydown", (e) => {
    if (e.key !== "Enter" || e.isComposing) return;
    const hits = [...state.matches].sort((a, b) => b.degree - a.degree);
    if (!hits.length) return;
    state.cursor = state.cursor < 0 && e.shiftKey ? hits.length - 1 : (state.cursor + (e.shiftKey ? -1 : 1) + hits.length) % hits.length;  // Enter 다음, Shift+Enter 이전
    $("#match").textContent = (state.cursor + 1) + "/" + hits.length;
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
