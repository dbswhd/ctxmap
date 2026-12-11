/* ctxmap ui — 색인 그래프를 캔버스에 펼친다.
   외부 라이브러리 없이 힘 기반 배치를 직접 계산한다. 노드를 클릭하면 그 심볼의
   호출자·피호출자·테스트만 남기고 나머지는 흐려지며, 오른쪽 인스펙터가 그 목록을 보여준다.
   데이터는 `/api/repos`와 `/api/graph`가 주는 것만 쓴다(서버가 읽기 전용으로 읽은 색인). */
"use strict";

(() => {
  const $ = (sel) => document.querySelector(sel);
  const canvas = $("#graph");
  const ctx = canvas.getContext("2d");
  const ALL_KINDS = ["calls", "imports", "inherits", "tests"];

  const state = {
    repos: [], repo: null, data: null,
    nodes: [], links: [],
    view: { x: 0, y: 0, k: 1 },
    kinds: new Set(ALL_KINDS),
    selected: null, hovered: null, matches: new Set(), cursor: -1,
    sim: { alpha: 0, running: false }, drag: null, notice: "",
    size: { w: 0, h: 0, dpr: 1 },
  };

  let color = null;
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  function readColors() {
    const cs = getComputedStyle(document.documentElement);
    const get = (name) => cs.getPropertyValue(name).trim();
    color = {
      paper: get("--paper"), ink: get("--ink"), line: get("--line"), mute: get("--mute"),
      accent: get("--accent"),
      tones: [1, 2, 3, 4, 5].map((i) => get(`--tone-${i}`)),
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
    state.repo = name;
    try { localStorage.setItem("ctxmap.ui.repo", name); } catch (_) { /* 저장 못 해도 그냥 연다 */ }
    const select = $("#repo");
    if (select.value !== name) select.value = name;
    let data;
    try {
      data = await getJSON(`/api/graph?repo=${encodeURIComponent(name)}`);
    } catch (err) {
      if (state.repo !== name) return;  // 레포를 바꾼 뒤 도착한 이전 응답은 버린다
      return showEmpty(`그래프를 못 읽었습니다 (${esc(err.message)}).`);
    }
    if (state.repo !== name) return;  // 빠르게 레포를 바꾸면 늦은 응답이 새 화면을 덮어쓰지 않게
    state.data = data;
    renderGauges(data.usage);
    if (!data.available) {
      const missing = data.reason === "missing";
      return showEmpty(missing
        ? `이 레포에는 아직 색인이 없습니다.<br><code>ctxmap map</code> 또는 <code>ctxmap index</code>를 한 번 돌리면 여기에 그래프가 그려집니다.`
        : `색인 파일을 읽지 못했습니다.<br><code>ctxmap index</code>로 다시 만들면 열립니다.`,
        missing ? "이 레포에는 색인이 없습니다." : "색인 파일을 읽지 못했습니다.");
    }
    $("#hint").hidden = true;
    $("#legend").hidden = false;
    state.notice = "";
    buildSim(data);
    attachInspector();
    renderInspector();
    presettle(240);
    fit();
  }

  function showEmpty(html, notice = "") {
    state.data = null;
    state.selected = null;
    state.notice = notice;
    state.nodes = [];
    state.links = [];
    const hint = $("#hint");
    hint.innerHTML = html;
    hint.hidden = false;
    $("#legend").hidden = true;
    $("#stats").textContent = "";
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    renderInspector();
  }

  /* ---------- 배치 ---------- */

  function buildSim(data) {
    const files = data.files.map((f) => f.path);
    const fileIndex = new Map(files.map((f, i) => [f, i]));
    const maxDegree = Math.max(1, ...data.nodes.map((n) => n.degree));
    const count = data.nodes.length;
    state.nodes = data.nodes.map((n, i) => {
      // 파일별로 부챗살을 나눠 놓고 시작하면 힘이 풀기 전에도 파일끼리 뭉쳐 보인다.
      const angle = (i / Math.max(1, count)) * Math.PI * 2 * 3;
      const radius = 40 + Math.sqrt(i + 1) * 26;
      const fi = fileIndex.get(n.file) ?? 0;
      return {
        ...n, i, x: Math.cos(angle) * radius, y: Math.sin(angle) * radius, vx: 0, vy: 0,
        r: 3.2 + 11 * Math.sqrt(n.degree / maxDegree),
        tone: color.tones[fi % color.tones.length], fileIndex: fi,
      };
    });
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
    $("#qcount").textContent = "";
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
      if (!state.kinds.has(link.kind)) continue;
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
    const d = state.data;
    if (d) {
      const s = d.stats;
      $("#stats").textContent = `${d.repo} · 파일 ${s.files} · 심볼 ${s.symbols} · 엣지 ${s.edges}`
        + ` — 그린 노드 ${s.nodes}${s.truncated ? `/${s.total_symbols}` : ""} · 선 ${s.links}`;
    }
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
      if (!state.kinds.has(link.kind)) continue;
      const near = focus && (link.a === state.selected || link.b === state.selected);
      const lit = searching && state.matches.has(link.a) && state.matches.has(link.b);
      ctx.beginPath();
      ctx.setLineDash(linkStyle(link.kind));
      ctx.lineWidth = (near ? 1.5 : 1) / zoom;
      ctx.strokeStyle = near ? color.accent : color.line;
      ctx.globalAlpha = focus ? (near ? 0.95 : 0.16) : searching ? (lit ? 1 : 0.12) : strong;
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
      const crowded = taken.some(hits) || dots.some((d) => d.n !== n && hits(d));
      if (crowded && !n.forced && !isSel && !isHover && !(fewMatches && rank === 1)) continue;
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

  /* ---------- 선택·인스펙터 ---------- */

  function selectNode(node) {
    state.selected = node;
    if (node) state.matches.clear();
    renderInspector();
    draw();
  }

  function shortFile(path) {
    const parts = String(path).split("/");
    return parts.length > 1 ? `…/${parts.slice(-2).join("/")}` : path;
  }

  function neighbourList(title, items, total) {
    if (!items || !items.length) return `<h2>${title}</h2><p class="empty">없습니다.</p>`;
    const more = total && total > items.length ? `<span class="count"> · ${items.length}/${total}</span>` : "";
    return `<h2>${title}${more}</h2><ul>` + items.map((it) => {
      const node = state.nodes.find((n) => n.name === it.name && n.file === it.file);
      return `<li><button type="button" data-node="${node ? node.i : ""}">`
        + `<span class="n">${esc(it.name)}</span><span class="f" title="${esc(it.file)}:${it.line}">${esc(shortFile(it.file))}:${it.line}</span></button></li>`;
    }).join("") + "</ul>";
  }

  function renderInspector() {
    const box = $("#inspector");
    const d = state.data;
    if (!d || !d.available) {
      box.innerHTML = `<p class="empty">${esc(state.notice || "레포를 고르면 색인 그래프가 여기 열립니다.")}</p>`;
      return;
    }
    const n = state.selected;
    if (!n) {
      const top = [...state.nodes].sort((a, b) => b.degree - a.degree).slice(0, 5);
      box.innerHTML = `<h2>색인</h2><p class="empty path">${esc(d.path)}<br>${d.stats.files}개 파일 · ${d.stats.symbols}개 심볼 · ${d.stats.edges}개 엣지</p>`
        + (d.modified.length ? `<p class="where"><b>작업 중</b> ${esc(d.modified.slice(0, 6).join(", "))}</p>` : "")
        + `<h2>허브</h2><ul>` + top.map((h) =>
          `<li><button type="button" data-node="${h.i}"><span class="n">${esc(h.name)}</span>`
          + `<span class="f" title="${esc(h.file)}">${esc(shortFile(h.file))} · ${h.degree}</span></button></li>`).join("") + "</ul>"
        + `<p class="empty">노드를 클릭하면 호출자·피호출자·테스트가 여기 붙습니다.</p>`;
      return;
    }
    const kind = n.kind === "module" ? "모듈" : n.kind === "class" ? "클래스" : "함수";
    box.innerHTML = `<h2>${kind}${n.modified ? ' · <span class="chip">작업 중</span>' : ""}</h2>`
      + `<p class="name">${esc(n.qualname || n.name)}</p>`
      + (n.sig && n.sig !== n.qualname ? `<p class="sig">${esc(n.sig)}</p>` : "")
      + `<p class="where" title="${esc(n.file)}"><b>${esc(shortFile(n.file))}</b>:${n.line}–${n.end_line}</p>`
      + `<p class="where">들어오는 선 ${n.in} · 나가는 선 ${n.degree - n.in}</p>`
      + neighbourList("호출자 · Callers", n.callers, n.caller_count)
      + neighbourList("피호출자 · Downstream", n.downstream, n.downstream_count)
      + neighbourList("테스트 · Tests", n.tests, n.test_count);
  }

  function attachInspector() {
    if (attachInspector.done) return;
    attachInspector.done = true;
    $("#inspector").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-node]");
      if (!btn || btn.dataset.node === "") return;
      const node = state.nodes[Number(btn.dataset.node)];
      if (!node) return;
      selectNode(node);
      center(node);
    });
  }

  function center(node) {
    state.view.x = state.size.w / 2 - node.x * state.view.k;
    state.view.y = state.size.h / 2 - node.y * state.view.k;
    draw();
  }

  /* ---------- 사용량 계기판 ---------- */

  function fmt(n) { return Number(n || 0).toLocaleString("ko-KR"); }

  function renderGauges(usage) {
    const box = $("#gauges");
    if (!usage) { box.innerHTML = ""; return; }
    const cmds = Object.entries(usage.by_cmd || {});
    box.innerHTML = `<span class="gauge"><i>실행</i><b>${fmt(usage.runs)}</b>회</span>`
      + `<span class="gauge"><i>평균 출력</i><b>${fmt(usage.avg_tokens)}</b>tok</span>`
      + `<span class="gauge"><i>평균 응답</i><b>${fmt(usage.avg_ms)}</b>ms</span>`
      + `<span class="cmds">${cmds.map(([cmd, v]) =>
        `<span>${esc(cmd)} <b>${fmt(v.runs)}</b> · ${fmt(v.tokens)}tok · ${fmt(v.ms)}ms</span>`).join("")}</span>`
      + (usage.recent && usage.recent.length
        ? `<details><summary>최근 ${usage.recent.length}회</summary><div class="recent"><table>`
          + usage.recent.map((r) => `<tr><td>${esc((r.ts || "").slice(5, 16).replace("T", " "))}</td>`
            + `<td>${esc(r.cmd)}${r.target ? " " + esc(r.target) : ""}</td>`
            + `<td>${fmt(r.tokens)}tok</td><td>${fmt(r.ms)}ms</td></tr>`).join("")
          + `</table></div></details>`
        : `<span class="gauge"><i>기록 없음</i></span>`);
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

  $("#reset").addEventListener("click", () => fit());

  $("#q").addEventListener("input", (e) => {
    const q = e.target.value.trim().toLowerCase();
    state.matches.clear();
    if (q) {
      for (const n of state.nodes) {
        if (n.name.toLowerCase().includes(q) || n.file.toLowerCase().includes(q)) state.matches.add(n);
      }
      if (state.selected) { state.selected = null; renderInspector(); }  // 검색이 스포트라이트를 대신한다
    }
    state.cursor = -1;
    $("#qcount").textContent = q ? `${state.matches.size}` : "";
    draw();
  });

  $("#q").addEventListener("keydown", (e) => {
    if (e.key !== "Enter") return;
    const hits = [...state.matches].sort((a, b) => b.degree - a.degree);
    if (!hits.length) return;
    state.cursor = (state.cursor + (e.shiftKey ? -1 : 1) + hits.length) % hits.length;  // Enter 다음, Shift+Enter 이전
    const node = hits[state.cursor];
    $("#qcount").textContent = `${state.cursor + 1}/${hits.length}`;
    state.selected = node;
    renderInspector();
    center(node);
  });

  document.getElementById("kinds").addEventListener("change", (e) => {
    const box = e.target.closest("input[data-kind]");
    if (!box) return;
    if (box.checked) state.kinds.add(box.dataset.kind); else state.kinds.delete(box.dataset.kind);
    box.closest("label").classList.toggle("on", box.checked);
    kick(0.6);
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { selectNode(null); e.target.blur?.(); }
    if (e.key === "/" && document.activeElement?.tagName !== "INPUT") {
      e.preventDefault();
      $("#q").focus();
    }
  });

  $("#repo").addEventListener("change", (e) => load(e.target.value));

  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    readColors();
    for (const n of state.nodes) n.tone = color.tones[n.fileIndex % color.tones.length];
    draw();
  });

  new ResizeObserver(resize).observe(canvas.parentElement);

  /* ---------- 시작 ---------- */

  async function init() {
    readColors();
    resize();
    document.querySelectorAll("#kinds label").forEach((l) => l.classList.add("on"));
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
    let last = null;
    try { last = localStorage.getItem("ctxmap.ui.repo"); } catch (_) { /* 무시 */ }
    const known = state.repos.find((r) => r.name === last);
    const pick = (known || state.repos.find((r) => r.available) || state.repos[0]).name;
    load(pick);
  }

  init();
})();
