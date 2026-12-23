/**
 * Obsidian Cryo-Glass v2.0 — Cockpit Charts, SVG Pipeline, Ctrl+K Command Palette & Embedded Live Logs
 * Zero external CDN dependencies · 100% CSP style-src 'self' compliant (zero inline style attributes).
 */
(() => {
  const HAZARD_COLORS = [
    { match: /普通/, color: "#10b981" },
    { match: /易燃/, color: "#f59e0b" },
    { match: /腐蚀|常规酸|酸|碱/, color: "#fb923c" },
    { match: /高毒|剧毒|重金属/, color: "#f43f5e" },
    { match: /发烟/, color: "#a78bfa" },
    { match: /强反应|氧化|爆炸/, color: "#f43f5e" },
    { match: /刺激|异味|溴碘/, color: "#38bdf8" },
    { match: /未知/, color: "#64748b" },
  ];

  const CHECK_SVG = `<svg width="13" height="13" viewBox="0 0 24 24" aria-hidden="true"><polyline points="20 6 9 17 4 12" stroke="currentColor" stroke-width="2.4" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>`;

  function escapeHtml(text) {
    return String(text ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  }

  function colorForCategory(name, idx) {
    const label = String(name || "");
    for (const rule of HAZARD_COLORS) {
      if (rule.match.test(label)) return rule.color;
    }
    const fallbacks = ["#2dd4bf", "#38bdf8", "#a78bfa", "#f59e0b", "#fb923c", "#64748b"];
    return fallbacks[idx % fallbacks.length];
  }

  function formatNumber(val) {
    const n = Number(val || 0);
    return Number.isFinite(n) ? n.toLocaleString("zh-CN") : "0";
  }

  function smoothCurvePath(pts) {
    if (!pts.length) return "";
    if (pts.length === 1) return `M ${pts[0][0].toFixed(1)},${pts[0][1].toFixed(1)}`;
    let d = `M ${pts[0][0].toFixed(1)},${pts[0][1].toFixed(1)}`;
    for (let i = 0; i < pts.length - 1; i++) {
      const p0 = pts[Math.max(0, i - 1)];
      const p1 = pts[i];
      const p2 = pts[i + 1];
      const p3 = pts[Math.min(pts.length - 1, i + 2)];
      const t = 0.22;
      const cp1x = p1[0] + (p2[0] - p0[0]) * t;
      const cp1y = p1[1] + (p2[1] - p0[1]) * t;
      const cp2x = p2[0] - (p3[0] - p1[0]) * t;
      const cp2y = p2[1] - (p3[1] - p1[1]) * t;
      const minY = Math.min(p1[1], p2[1]);
      const maxY = Math.max(p1[1], p2[1]);
      const c1y = Math.max(minY, Math.min(maxY, cp1y));
      const c2y = Math.max(minY, Math.min(maxY, cp2y));
      d += ` C ${cp1x.toFixed(1)},${c1y.toFixed(1)} ${cp2x.toFixed(1)},${c2y.toFixed(1)} ${p2[0].toFixed(1)},${p2[1].toFixed(1)}`;
    }
    return d;
  }

  function renderSparkline(svg, points) {
    if (!svg) return;
    const vals = points.map((p) => Number(p.approved || 0) + Number(p.review || 0));
    const maxVal = Math.max(1, ...vals);
    const w = 88;
    const h = 34;
    const padX = 4;
    const padY = 5;
    const step = vals.length > 1 ? (w - padX * 2) / (vals.length - 1) : 0;
    const pts = vals.map((v, i) => [
      padX + i * step,
      h - padY - (v / maxVal) * (h - padY * 2),
    ]);
    const pathD = pts.length ? smoothCurvePath(pts) : `M ${padX},${h - padY} L ${w - padX},${h - padY}`;
    const areaD = pts.length
      ? `${pathD} L ${(w - padX).toFixed(1)},${h - padY} L ${padX},${h - padY} Z`
      : "";
    svg.innerHTML = `
      <defs>
        <linearGradient id="sparkGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="var(--teal)" stop-opacity="0.38"/>
          <stop offset="100%" stop-color="var(--teal)" stop-opacity="0"/>
        </linearGradient>
      </defs>
      ${areaD ? `<path d="${areaD}" fill="url(#sparkGrad)" stroke="none"/>` : ""}
      <path d="${pathD}" fill="none" stroke="var(--teal)" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>
    `;
  }

  let lastTrendData = [];
  let trendResizeObserver = null;

  function renderTrendChart(svg, trend) {
    if (!svg) return;
    const list = Array.isArray(trend) && trend.length ? trend : [];
    lastTrendData = list;
    const wrapRect = svg.parentElement?.getBoundingClientRect();
    const W = Math.max(320, Math.round(wrapRect?.width || 640));
    const H = Math.max(216, Math.round(wrapRect?.height || 240));
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    const padL = 50;
    const padR = 24;
    const padT = 22;
    const padB = 30;
    const plotW = Math.max(120, W - padL - padR);
    const plotH = Math.max(100, H - padT - padB);
    const baseY = padT + plotH;

    const totals = list.map((d) => Number(d.approved || 0) + Number(d.review || 0));
    const maxY = Math.max(4, ...totals);
    const gridSteps = 4;
    const gridLines = [];
    for (let i = 0; i <= gridSteps; i++) {
      const ratio = i / gridSteps;
      const y = padT + plotH * (1 - ratio);
      const tickVal = Math.round(maxY * ratio);
      gridLines.push(`
        <line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="var(--line-soft)" stroke-width="1" stroke-dasharray="${i === 0 ? "" : "3 5"}"/>
        <text x="${padL - 10}" y="${(y + 4).toFixed(1)}" text-anchor="end" fill="var(--muted)" font-size="11">${formatNumber(tickVal)}</text>
      `);
    }

    const n = Math.max(1, list.length);
    const stepX = n > 1 ? plotW / (n - 1) : 0;
    const labelStride = Math.ceil(38 / Math.max(stepX, 1));
    const pts = [];
    const bars = [];
    const labels = [];
    const dots = [];
    const hitAreas = [];
    const hitW = n > 1 ? stepX : plotW;

    list.forEach((item, idx) => {
      const x = n > 1 ? padL + idx * stepX : padL + plotW / 2;
      const approved = Number(item.approved || 0);
      const review = Number(item.review || 0);
      const total = approved + review;
      const yTotal = padT + plotH * (1 - total / maxY);
      const barH = review > 0 ? Math.max(5, (review / maxY) * plotH) : 0;
      const barY = baseY - barH;

      pts.push([x, yTotal]);
      if (review > 0) {
        bars.push(
          `<rect x="${(x - 6).toFixed(1)}" y="${barY.toFixed(1)}" width="12" height="${barH.toFixed(1)}" rx="3" fill="var(--amber)" fill-opacity="0.42" stroke="var(--amber)" stroke-width="1"/>`
        );
      }
      dots.push(
        `<circle class="trend-dot" data-idx="${idx}" cx="${x.toFixed(1)}" cy="${yTotal.toFixed(1)}" r="3.8" fill="var(--teal)" stroke="var(--surface-solid)" stroke-width="1.6"/>`
      );
      const isLast = idx === list.length - 1;
      if (isLast || (idx % labelStride === 0 && n - 1 - idx >= labelStride)) {
        labels.push(
          `<text x="${x.toFixed(1)}" y="${H - 8}" text-anchor="middle" fill="${isLast ? "var(--teal)" : "var(--muted)"}" font-size="11" font-weight="${isLast ? "600" : "400"}">${escapeHtml(item.date || "")}</text>`
        );
      }
      const hx = Math.max(padL, x - hitW / 2);
      const hw = Math.min(W - padR - hx, hitW);
      hitAreas.push(
        `<rect class="trend-hit" data-idx="${idx}" x="${hx.toFixed(1)}" y="${padT}" width="${Math.max(16, hw).toFixed(1)}" height="${plotH}" fill="transparent" stroke="none"/>`
      );
    });

    const lineD = smoothCurvePath(pts);
    const areaD =
      pts.length > 1
        ? `${lineD} L ${pts[pts.length - 1][0].toFixed(1)},${baseY.toFixed(1)} L ${pts[0][0].toFixed(1)},${baseY.toFixed(1)} Z`
        : "";

    svg.innerHTML = `
      <defs>
        <linearGradient id="cockpitAreaGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="var(--teal)" stop-opacity="0.34"/>
          <stop offset="85%" stop-color="var(--teal)" stop-opacity="0.03"/>
          <stop offset="100%" stop-color="var(--teal)" stop-opacity="0"/>
        </linearGradient>
        <filter id="tealGlow" x="-10%" y="-20%" width="120%" height="140%">
          <feGaussianBlur stdDeviation="2.8" result="blur"/>
          <feMerge>
            <feMergeNode in="blur"/>
            <feMergeNode in="SourceGraphic"/>
          </feMerge>
        </filter>
      </defs>
      ${gridLines.join("")}
      <line class="trend-crosshair" x1="0" y1="${padT}" x2="0" y2="${baseY}" stroke="var(--teal-line)" stroke-width="1" stroke-dasharray="3 3" hidden/>
      ${areaD ? `<path d="${areaD}" fill="url(#cockpitAreaGrad)" stroke="none"/>` : ""}
      ${bars.join("")}
      ${lineD ? `<path d="${lineD}" fill="none" stroke="var(--teal)" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" filter="url(#tealGlow)"/>` : ""}
      ${dots.join("")}
      ${labels.join("")}
      <g class="trend-hover-tip" hidden>
        <rect width="164" height="44" rx="9" fill="var(--surface-elevated)" stroke="var(--teal-line)" stroke-width="1"/>
        <text class="trend-tip-date" x="11" y="17" fill="var(--muted)" font-size="10.5"></text>
        <text class="trend-tip-val" x="11" y="34" fill="var(--ink)" font-size="12" font-weight="600"></text>
      </g>
      ${hitAreas.join("")}
    `;

    const tipGroup = svg.querySelector(".trend-hover-tip");
    const tipDate = svg.querySelector(".trend-tip-date");
    const tipVal = svg.querySelector(".trend-tip-val");
    const crosshair = svg.querySelector(".trend-crosshair");
    const dotEls = Array.from(svg.querySelectorAll(".trend-dot"));

    function showHover(idx) {
      const item = list[idx];
      const pt = pts[idx];
      if (!item || !pt || !tipGroup || !crosshair) return;
      const [px, py] = pt;
      const total = Number(item.approved || 0) + Number(item.review || 0);
      const boxW = 164;
      const boxH = 44;
      // Place tooltip cleanly beside high peaks so it never covers the curve or active dot
      let bx = px + 14;
      if (bx + boxW > W - padR) bx = px - boxW - 14;
      const by = Math.max(padT, Math.min(baseY - boxH - 4, py - boxH / 2));

      tipDate.textContent = `${item.date || ""} 审批统计`;
      tipVal.textContent = `${formatNumber(total)} 条 · 复核 ${formatNumber(item.review || 0)}`;
      tipGroup.setAttribute("transform", `translate(${bx.toFixed(1)}, ${by.toFixed(1)})`);
      tipGroup.removeAttribute("hidden");

      crosshair.setAttribute("x1", px.toFixed(1));
      crosshair.setAttribute("x2", px.toFixed(1));
      crosshair.removeAttribute("hidden");

      dotEls.forEach((el, i) => el.setAttribute("r", i === idx ? "5.6" : "3.8"));
    }

    function hideHover() {
      tipGroup?.setAttribute("hidden", "");
      crosshair?.setAttribute("hidden", "");
      dotEls.forEach((el) => el.setAttribute("r", "3.8"));
    }

    svg.querySelectorAll(".trend-hit").forEach((rect) => {
      const idx = Number(rect.getAttribute("data-idx"));
      rect.addEventListener("mouseenter", () => showHover(idx));
      rect.addEventListener("focus", () => showHover(idx));
    });
    svg.onmouseleave = hideHover;
  }

  function renderDonut(svg, legendEl, categories) {
    if (!svg || !legendEl) return;
    const entries = Object.entries(categories || {})
      .map(([k, v]) => [String(k), Number(v || 0)])
      .filter(([, v]) => v > 0)
      .sort((a, b) => b[1] - a[1]);

    const total = entries.reduce((sum, [, v]) => sum + v, 0);
    const r = 68;
    const cx = 93;
    const cy = 93;
    const C = 2 * Math.PI * r;

    if (!total) {
      svg.innerHTML = `
        <circle cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="var(--line)" stroke-width="19"/>
        <text x="${cx}" y="${cy + 4}" text-anchor="middle" fill="var(--muted)" font-size="12">暂无分类数据</text>
      `;
      legendEl.innerHTML = `<div class="cockpit-legend-item"><span>运行批次后自动展示分布</span></div>`;
      return;
    }

    const topEntries = entries.slice(0, 6);
    const restCount = entries.slice(6).reduce((sum, [, v]) => sum + v, 0);
    if (restCount > 0) topEntries.push(["其他类别", restCount]);

    let offset = 0;
    const segments = [];
    const legendRows = [];

    topEntries.forEach(([name, count], idx) => {
      const frac = count / total;
      const len = frac * C;
      const color = colorForCategory(name, idx);
      const pct = (frac * 100).toFixed(1);
      segments.push(`
        <circle cx="${cx}" cy="${cy}" r="${r}" fill="none"
          stroke="${color}" stroke-width="19"
          stroke-dasharray="${Math.max(1.5, len - 2.8).toFixed(2)} ${C.toFixed(2)}"
          stroke-dashoffset="${(-offset).toFixed(2)}"
          transform="rotate(-90 ${cx} ${cy})">
          <title>${escapeHtml(name)}: ${formatNumber(count)} (${pct}%)</title>
        </circle>
      `);
      offset += len;
      legendRows.push(`
        <div class="cockpit-legend-item">
          <svg viewBox="0 0 10 10" width="9" height="9" aria-hidden="true"><circle cx="5" cy="5" r="4.5" fill="${color}" stroke="none"/></svg>
          <span class="cockpit-legend-name">${escapeHtml(name)}</span>
          <span class="cockpit-legend-num">${formatNumber(count)}</span>
          <span class="cockpit-legend-count">${pct}%</span>
        </div>
      `);
    });

    svg.innerHTML = `
      <circle cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="var(--line-soft)" stroke-width="19"/>
      ${segments.join("")}
      <text x="${cx}" y="${cy - 2}" text-anchor="middle" fill="var(--ink)" font-size="21" font-weight="700">${formatNumber(total)}</text>
      <text x="${cx}" y="${cy + 16}" text-anchor="middle" fill="var(--muted)" font-size="11">已归档试剂</text>
    `;
    legendEl.innerHTML = legendRows.join("");
  }

  function updatePipelineFromStatus(status) {
    const stepper = document.getElementById("cockpitPipelineStepper");
    const bar = document.getElementById("cockpitPipelineProgress");
    if (!stepper || !bar || !status) return;

    const nodes = Array.from(stepper.querySelectorAll(".pipeline-node"));
    const running = Boolean(status.running);
    const exitCode = status.exit_code;
    const summary = status.run_summary || {};

    let activeStage = 0;
    if (running) {
      if (Number(summary.write_success || 0) > 0 || Number(summary.api_write_attempt || 0) > 0) {
        activeStage = 4;
      } else if (Number(summary.llm_batches || 0) > 0 || Number(summary.page_suggestions || 0) > 0) {
        activeStage = 3;
      } else if (Number(summary.chemical_public_requests || 0) > 0 || Number(summary.chemical_cache_hits || 0) > 0) {
        activeStage = 2;
      } else {
        activeStage = 1;
      }
    } else if (exitCode === 0 || status.state === "succeeded" || status.last_result === "succeeded" || status.finished_at) {
      activeStage = 6;
    } else if ((typeof exitCode === "number" && exitCode !== 0) || status.state === "failed") {
      activeStage = 3;
    }

    const failed = !running && ((typeof exitCode === "number" && exitCode !== 0) || status.state === "failed");
    nodes.forEach((node, idx) => {
      const stage = idx + 1;
      const dot = node.querySelector(".pipeline-node-dot");
      node.classList.remove("is-done", "is-active", "is-failed");
      if (activeStage === 6 || stage < activeStage) {
        node.classList.add("is-done");
        if (dot) dot.innerHTML = CHECK_SVG;
      } else if (stage === activeStage) {
        node.classList.add(failed ? "is-failed" : "is-active");
        if (dot) dot.textContent = failed ? "!" : String(stage);
      } else {
        if (dot) dot.textContent = String(stage);
      }
    });

    const pct = activeStage === 6 ? 100 : activeStage === 0 ? 0 : Math.min(92, activeStage * 20 - 8);
    bar.value = pct;
  }

  async function refreshCockpit() {
    if (document.body.dataset.page !== "overview") return;
    try {
      const [metricsRes, statusRes] = await Promise.all([
        fetch("/api/cockpit_metrics", { credentials: "same-origin" }),
        fetch("/api/status", { credentials: "same-origin" }),
      ]);
      if (metricsRes.ok) {
        const data = await metricsRes.json();
        const totalEl = document.getElementById("cockpitTotalProcessed");
        const deltaEl = document.getElementById("cockpitTodayDelta");
        const memSubEl = document.getElementById("cockpitMemorySub");
        const rateEl = document.getElementById("cockpitReusableRate");
        const detailEl = document.getElementById("cockpitReusableDetail");
        const ringEl = document.getElementById("cockpitReusableRing");
        const writeRateEl = document.getElementById("cockpitWriteRate");
        const writeBarEl = document.getElementById("cockpitWriteBar");
        const writeSubEl = document.getElementById("cockpitWriteSub");
        const reviewCard = document.getElementById("cockpitReviewCard");
        const navBadge = document.getElementById("navReviewBadge");

        if (totalEl) totalEl.textContent = formatNumber(data.total_processed);
        if (deltaEl) deltaEl.textContent = `+${formatNumber(data.today_count)} 今日`;
        if (memSubEl) memSubEl.textContent = `记忆库 ${formatNumber(data.memory_total)} 条`;
        if (rateEl) rateEl.textContent = `${Number(data.reusable_rate || 0).toFixed(1)}%`;
        if (detailEl) {
          detailEl.textContent = `可复用 ${formatNumber(data.memory_reusable)} · 核验 ${formatNumber(data.memory_verified)}`;
        }
        if (ringEl) {
          const C = 138.23;
          const pct = Math.max(0, Math.min(100, Number(data.reusable_rate || 0)));
          ringEl.setAttribute("stroke-dashoffset", (C * (1 - pct / 100)).toFixed(2));
        }
        if (writeRateEl) {
          writeRateEl.textContent = data.write_success_rate !== null && data.write_success_rate !== undefined
            ? `${data.write_success_rate}%`
            : "待运行";
        }
        if (writeBarEl) {
          writeBarEl.value = Number(data.write_success_rate ?? 0);
        }
        if (writeSubEl) {
          writeSubEl.textContent = `成功 ${formatNumber(data.write_success)} · 失败 ${formatNumber(data.write_failure)}`;
        }
        if (reviewCard) {
          reviewCard.classList.toggle("kpi-alert", Number(data.pending_review || 0) > 0);
        }
        if (navBadge) {
          const pending = Number(data.pending_review || 0);
          navBadge.textContent = String(pending);
          navBadge.hidden = pending <= 0;
        }

        renderSparkline(document.getElementById("cockpitSparkline"), data.trend_7d || []);
        const trend = data.trend_15d || data.trend_7d || [];
        const trendTitle = document.getElementById("cockpitTrendTitle");
        if (trendTitle && trend.length) trendTitle.textContent = `近${trend.length}日审批吞吐趋势`;
        renderTrendChart(document.getElementById("cockpitTrendSvg"), trend);
        renderDonut(
          document.getElementById("cockpitDonutSvg"),
          document.getElementById("cockpitDonutLegend"),
          data.categories || {}
        );
      }
      if (statusRes.ok) {
        const statusPayload = await statusRes.json();
        updatePipelineFromStatus(statusPayload.status);
        const topGate = document.getElementById("topbarSafetyGate");
        const topPill = document.getElementById("topbarSafetyPill");
        const autoPass = statusPayload.runtime?.auto_pass === "true";
        if (topGate) topGate.textContent = autoPass ? "自动通过" : "受控";
        if (topPill) topPill.classList.toggle("is-autopass", autoPass);
      }
    } catch (_) {
      // Keep server-rendered defaults if polling fails transiently.
    }
  }

  /* --- Global Command Palette (Ctrl+K) wired to real /api/memory --- */
  function initCommandPalette() {
    const dialog = document.getElementById("cmdPaletteDialog");
    const trigger = document.getElementById("cmdPaletteTrigger");
    const closeBtn = document.getElementById("cmdPaletteClose");
    const input = document.getElementById("cmdPaletteInput");
    const results = document.getElementById("cmdPaletteResults");
    if (!dialog || !input || !results) return;

    const QUICK_COMMANDS = [
      { label: "总览驾驶舱", sub: "/", action: () => { window.location.href = "/"; } },
      { label: "任务作业台 · 发起批次审批", sub: "/run", action: () => { window.location.href = "/run"; } },
      { label: "核验中心 · 审批建议", sub: "/suggestions", action: () => { window.location.href = "/suggestions"; } },
      { label: "核验中心 · 人工复核队列", sub: "/review", action: () => { window.location.href = "/review"; } },
      { label: "试剂知识库 · 历史记忆检索", sub: "/memory", action: () => { window.location.href = "/memory"; } },
      { label: "运维与设置", sub: "/settings", action: () => { window.location.href = "/settings"; } },
      { label: "产物下载", sub: "/artifacts", action: () => { window.location.href = "/artifacts"; } },
      { label: "全屏运行日志", sub: "/logs", action: () => { window.location.href = "/logs"; } },
      { label: "切换深浅主题（深色驾驶舱 / 浅色白瓷）", sub: "Theme", action: () => { document.getElementById("themeToggle")?.click(); dialog.close(); } },
    ];

    let debounceTimer = 0;

    function renderList(memoryRows, query) {
      const q = String(query || "").trim().toLowerCase();
      const matchedCmds = QUICK_COMMANDS.filter(
        (c) => !q || c.label.toLowerCase().includes(q) || c.sub.toLowerCase().includes(q)
      );
      results.innerHTML = "";

      if (memoryRows.length) {
        const heading = document.createElement("div");
        heading.className = "cmd-group-title";
        heading.textContent = "试剂知识库匹配";
        results.appendChild(heading);
        for (const row of memoryRows.slice(0, 6)) {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "cmd-item";
          const name = row.raw_name || row.standard_name || "-";
          const cas = row.cas || "缺 CAS";
          const cat = row.erp_category || row.final_category || "-";
          btn.innerHTML = `<strong>${escapeHtml(name)}</strong><span class="cmd-item-sub">${escapeHtml(cas)} · ${escapeHtml(cat)}</span>`;
          btn.addEventListener("click", () => {
            window.location.href = `/memory`;
          });
          results.appendChild(btn);
        }
      }

      if (matchedCmds.length) {
        const heading = document.createElement("div");
        heading.className = "cmd-group-title";
        heading.textContent = "快捷导航与操作";
        results.appendChild(heading);
        for (const cmd of matchedCmds) {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "cmd-item";
          btn.innerHTML = `<strong>${escapeHtml(cmd.label)}</strong><span class="cmd-item-sub">${escapeHtml(cmd.sub)}</span>`;
          btn.addEventListener("click", cmd.action);
          results.appendChild(btn);
        }
      }
    }

    function openPalette() {
      if (dialog.open) return;
      input.value = "";
      renderList([], "");
      dialog.showModal();
      input.focus();
    }

    trigger?.addEventListener("click", openPalette);
    closeBtn?.addEventListener("click", () => dialog.close());
    dialog.addEventListener("click", (e) => {
      if (e.target === dialog) dialog.close();
    });

    document.addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        if (dialog.open) dialog.close();
        else openPalette();
      }
    });

    input.addEventListener("input", () => {
      const q = input.value.trim();
      window.clearTimeout(debounceTimer);
      if (q.length < 2) {
        renderList([], q);
        return;
      }
      debounceTimer = window.setTimeout(async () => {
        try {
          const res = await fetch(`/api/memory?q=${encodeURIComponent(q)}&limit=6`, { credentials: "same-origin" });
          if (res.ok) {
            const payload = await res.json();
            renderList(payload.preview || [], q);
          }
        } catch (_) {
          renderList([], q);
        }
      }, 180);
    });
  }

  /* --- Embedded Live Log Tailer inside Mission Control (/run) --- */
  function initRunLiveTerminal() {
    if (document.body.dataset.page !== "run") return;
    const details = document.getElementById("runLiveLogDetails");
    const pre = document.getElementById("runLiveLogBox");
    const refreshBtn = document.getElementById("runLiveLogRefresh");
    const previewEl = document.getElementById("runLiveLogPreview");
    const toggleLabel = document.getElementById("runLiveLogToggleLabel");
    if (!pre) return;

    const STORAGE_KEY = "reagent_ui_run_log_open";
    if (details) {
      try {
        details.open = localStorage.getItem(STORAGE_KEY) === "1";
      } catch (_) {
        details.open = false;
      }
      if (toggleLabel) toggleLabel.textContent = details.open ? "收起" : "展开";
      details.addEventListener("toggle", () => {
        if (toggleLabel) toggleLabel.textContent = details.open ? "收起" : "展开";
        try {
          localStorage.setItem(STORAGE_KEY, details.open ? "1" : "0");
        } catch (_) {}
        if (details.open) pullLogs();
      });
    }

    const fullLogLink = details?.querySelector('a[href="/logs"]');
    fullLogLink?.addEventListener("click", (event) => {
      event.stopPropagation();
    });

    function updatePreview(lines) {
      if (!previewEl) return;
      for (let i = lines.length - 1; i >= 0; i--) {
        const line = String(lines[i] || "").trim();
        if (line) {
          previewEl.textContent = line.length > 88 ? `${line.slice(0, 88)}…` : line;
          return;
        }
      }
      previewEl.textContent = "暂无运行日志输出";
    }

    async function pullLogs() {
      try {
        const res = await fetch("/api/log_tail?lines=40", { credentials: "same-origin" });
        if (!res.ok) return;
        const payload = await res.json();
        const lines = Array.isArray(payload.log_tail)
          ? payload.log_tail
          : (Array.isArray(payload.lines) ? payload.lines : []);
        pre.textContent = lines.length ? lines.join("\n") : "暂无运行日志输出。启动任务后此处实时滚动显示最新进度。";
        updatePreview(lines);
        if (!details || details.open) {
          pre.scrollTop = pre.scrollHeight;
        }
      } catch (_) {}
    }

    refreshBtn?.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      pullLogs();
    });

    let wasRunning = document.body.dataset.taskRunning === "true";
    window.addEventListener("reagent:task-state", (event) => {
      const running = Boolean(event.detail?.running);
      if (!wasRunning && running && details) {
        details.open = true;
        pullLogs();
      }
      wasRunning = running;
    });

    pullLogs();
    window.setInterval(() => {
      const isOpen = !details || details.open;
      const isRunning = document.body.dataset.taskRunning === "true";
      if (!document.hidden && (isOpen || isRunning)) {
        pullLogs();
      }
    }, 6000);
  }

  /* --- Suggestions Quick Search & Hazard Pill Filtering --- */
  function initSuggestionsQuickFilter() {
    if (document.body.dataset.page !== "suggestions") return;
    const searchInput = document.getElementById("suggestionSearchInput");
    const pillsWrap = document.getElementById("suggestionFilterPills");
    const tbody = document.getElementById("suggestionTable");
    if (!searchInput || !pillsWrap || !tbody) return;

    let activeFilter = "all";

    function applyFilter() {
      const q = searchInput.value.trim().toLowerCase();
      const rows = Array.from(tbody.querySelectorAll("tr"));
      for (const row of rows) {
        if (row.classList.contains("table-empty-row")) continue;
        const text = (row.textContent || "").toLowerCase();
        const matchesQuery = !q || text.includes(q);
        let matchesPill = true;
        if (activeFilter === "review") {
          matchesPill = text.includes("需复核") || text.includes("待复核") || text.includes("是");
        } else if (activeFilter !== "all") {
          matchesPill = text.includes(activeFilter.toLowerCase());
        }
        row.hidden = !(matchesQuery && matchesPill);
      }
    }

    searchInput.addEventListener("input", applyFilter);
    pillsWrap.addEventListener("click", (event) => {
      const btn = event.target.closest(".filter-pill-btn");
      if (!btn) return;
      activeFilter = btn.dataset.filter || "all";
      pillsWrap.querySelectorAll(".filter-pill-btn").forEach((el) => el.classList.toggle("active", el === btn));
      applyFilter();
    });

    const observer = new MutationObserver(applyFilter);
    observer.observe(tbody, { childList: true });
  }

  function initTrendResizeObserver() {
    const wrap = document.getElementById("cockpitTrendWrap");
    const svg = document.getElementById("cockpitTrendSvg");
    if (!wrap || !svg || typeof ResizeObserver !== "function" || trendResizeObserver) return;
    let rafId = 0;
    let lastW = 0;
    let lastH = 0;
    trendResizeObserver = new ResizeObserver((entries) => {
      const box = entries[0]?.contentRect;
      if (!box) return;
      const w = Math.round(box.width);
      const h = Math.round(box.height);
      if (Math.abs(w - lastW) < 4 && Math.abs(h - lastH) < 4) return;
      lastW = w;
      lastH = h;
      if (rafId) window.cancelAnimationFrame(rafId);
      rafId = window.requestAnimationFrame(() => {
        if (lastTrendData.length) renderTrendChart(svg, lastTrendData);
      });
    });
    trendResizeObserver.observe(wrap);
  }

  /* --- CodeBuddy CLI Global Model Switcher (/settings) --- */
  function initCodebuddyGlobalModel() {
    if (document.body.dataset.page !== "settings") return;
    const select = document.getElementById("codebuddyGlobalModelSelect");
    const customInput = document.getElementById("codebuddyGlobalModelCustom");
    const refreshBtn = document.getElementById("refreshCodebuddyModels");
    const saveBtn = document.getElementById("saveCodebuddyGlobalModel");
    const statusEl = document.getElementById("codebuddyGlobalModelStatus");
    const overrideSelect = document.getElementById("workbuddyHeadlessModelSelect");
    if (!select || !customInput || !saveBtn || !statusEl) return;

    const CUSTOM_VALUE = "__custom__";
    let headlessOverride = "";

    function syncCustomVisibility() {
      const isCustom = select.value === CUSTOM_VALUE || select.options.length === 0;
      customInput.hidden = !isCustom;
    }

    function populateHeadlessOverrideSelect(supportedModels) {
      if (!overrideSelect) return;
      const current = String(overrideSelect.value || overrideSelect.dataset.currentModel || "").trim();
      const list = Array.isArray(supportedModels) ? [...supportedModels] : [];
      if (current && !list.includes(current)) {
        list.unshift(current);
      }
      overrideSelect.replaceChildren();
      const defaultOpt = document.createElement("option");
      defaultOpt.value = "";
      defaultOpt.textContent = "沿用 CodeBuddy 全局默认模型";
      overrideSelect.appendChild(defaultOpt);
      for (const m of list) {
        const opt = document.createElement("option");
        opt.value = m;
        opt.textContent = m;
        overrideSelect.appendChild(opt);
      }
      overrideSelect.value = current;
      overrideSelect.dataset.currentModel = current;
    }

    function renderStatus(currentModel, extraNote = "") {
      const parts = [];
      parts.push(currentModel ? `当前全局默认模型：${currentModel}` : "当前全局默认模型：未设置");
      if (headlessOverride) {
        parts.push(`注意：项目级“无头模型”已设为 ${headlessOverride}，将优先覆盖全局模型`);
      }
      if (extraNote) parts.push(extraNote);
      statusEl.textContent = parts.join(" · ");
    }

    function populateOptions(currentModel, supportedModels) {
      const list = Array.isArray(supportedModels) ? [...supportedModels] : [];
      if (currentModel && !list.includes(currentModel)) {
        list.unshift(currentModel);
      }
      select.replaceChildren();
      for (const m of list) {
        const opt = document.createElement("option");
        opt.value = m;
        opt.textContent = m;
        select.appendChild(opt);
      }
      const customOpt = document.createElement("option");
      customOpt.value = CUSTOM_VALUE;
      customOpt.textContent = list.length ? "自定义模型…" : "手动输入模型 ID…";
      select.appendChild(customOpt);

      if (currentModel && list.includes(currentModel)) {
        select.value = currentModel;
      } else {
        select.value = CUSTOM_VALUE;
        if (currentModel) customInput.value = currentModel;
      }
      syncCustomVisibility();
      populateHeadlessOverrideSelect(supportedModels);
    }

    select.addEventListener("change", () => {
      syncCustomVisibility();
      if (select.value === CUSTOM_VALUE) customInput.focus();
    });

    async function loadGlobalModel(forceRefresh = false) {
      if (refreshBtn) refreshBtn.disabled = true;
      if (forceRefresh) statusEl.textContent = "正在从 CodeBuddy CLI 拉取最新可用模型列表…";
      try {
        const url = forceRefresh
          ? "/api/settings/codebuddy_global_model?refresh=true"
          : "/api/settings/codebuddy_global_model";
        const res = await fetch(url, { credentials: "same-origin" });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (!data || typeof data !== "object" || (!("model" in data) && !("supported_models" in data))) {
          populateOptions("", []);
          statusEl.textContent = "未能读取 CodeBuddy 全局配置，可手动输入模型 ID 后保存。";
          return;
        }
        headlessOverride = String(data.headless_override || "").trim();
        const current = String(data.model || "").trim();
        const models = Array.isArray(data.supported_models) ? data.supported_models : [];
        populateOptions(current, models);
        const countNote = models.length ? `已加载 ${models.length} 个可选模型` : "未检测到 CLI 模型列表，可手动输入";
        renderStatus(current, data.error || countNote);
      } catch (_) {
        populateOptions("", []);
        statusEl.textContent = "读取 CodeBuddy 全局模型失败，请检查本地配置或稍后重试。";
      } finally {
        if (refreshBtn) refreshBtn.disabled = false;
      }
    }

    refreshBtn?.addEventListener("click", () => loadGlobalModel(true));

    saveBtn.addEventListener("click", async () => {
      const chosen = (select.value === CUSTOM_VALUE ? customInput.value : select.value).trim();
      if (!chosen) {
        statusEl.textContent = "请先选择或输入有效的模型名称。";
        if (select.value === CUSTOM_VALUE) customInput.focus();
        return;
      }
      saveBtn.disabled = true;
      statusEl.textContent = `正在保存全局模型 ${chosen}…`;
      try {
        const csrf = document.querySelector('meta[name="reagent-csrf"]')?.content || "";
        const res = await fetch("/api/settings/codebuddy_global_model", {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "Content-Type": "application/json",
            "X-Reagent-CSRF": csrf,
          },
          body: JSON.stringify({ model: chosen }),
        });
        const payload = await res.json().catch(() => ({}));
        if (!res.ok) {
          throw new Error(payload.detail || `保存失败 (HTTP ${res.status})`);
        }
        const savedModel = String(payload.model || chosen);
        const existingOpts = Array.from(select.options).map((o) => o.value).filter((v) => v !== CUSTOM_VALUE);
        if (!existingOpts.includes(savedModel)) existingOpts.unshift(savedModel);
        populateOptions(savedModel, existingOpts);
        renderStatus(savedModel, "已写入 ~/.codebuddy/settings.json");
        if (typeof window.notifyToast === "function") {
          window.notifyToast(`CodeBuddy 全局模型已切换为 ${savedModel}`, "success");
        }
      } catch (err) {
        statusEl.textContent = err.message || "保存失败";
        if (typeof window.notifyToast === "function") {
          window.notifyToast(err.message || "保存全局模型失败", "error");
        }
      } finally {
        saveBtn.disabled = false;
      }
    });

    loadGlobalModel();
  }

  document.addEventListener("DOMContentLoaded", () => {
    initCommandPalette();
    if (document.body.dataset.page === "overview") {
      initTrendResizeObserver();
      refreshCockpit();
      window.setInterval(() => {
        if (!document.hidden) refreshCockpit();
      }, 15000);
    }
    initRunLiveTerminal();
    initSuggestionsQuickFilter();
    initCodebuddyGlobalModel();
  });
})();
