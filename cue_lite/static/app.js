(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const esc = (s) =>
    String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  const state = {
    data: null,
    filter: "all",
    kw: "",
    lastKey: "",
    qr: null,
    qrTimer: null,
    qrPolling: false,
    manual: { query: "", results: [], status: "" },
  };

  const STATES = {
    idle: { label: "未追更", cls: "grey" },
    queued: { label: "等待搜索", cls: "blue" },
    searching: { label: "搜索中", cls: "blue" },
    no_resource: { label: "未找到资源", cls: "warn" },
    transferring: { label: "转存中", cls: "blue" },
    completed: { label: "已入库", cls: "ok" },
    exists: { label: "夸克已有", cls: "ok" },
    failed: { label: "失败", cls: "danger" },
  };

  const FILTERS = [
    { key: "all", label: "全部" },
    { key: "sync", label: "同步列表" },
    { key: "done", label: "已入库" },
    { key: "failed", label: "失败" },
    { key: "idle", label: "未追更" },
  ];

  // ---------- helpers ----------

  async function api(path, { method = "GET", body } = {}) {
    const opts = { method, headers: {} };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(path, opts);
    let data = null;
    try {
      data = await res.json();
    } catch {
      data = null;
    }
    if (!res.ok) {
      const msg = (data && (data.detail || data.message)) || `请求失败 (${res.status})`;
      throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
    }
    return data;
  }

  let toastTimer = null;
  function showToast(text, isError = false) {
    const el = $("#toast");
    el.textContent = text;
    el.className = `toast${isError ? " error" : ""}`;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 2800);
  }

  function formatSize(bytes) {
    const n = Number(bytes || 0);
    if (!n) return "";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let v = n;
    let i = 0;
    while (v >= 1024 && i < units.length - 1) {
      v /= 1024;
      i += 1;
    }
    return `${v >= 100 ? v.toFixed(0) : v.toFixed(1)} ${units[i]}`;
  }

  function resLabel(r) {
    const n = Number(r || 0);
    if (n >= 2160) return "4K";
    if (n > 0) return `${n}p`;
    return "";
  }

  function formatTime(ts) {
    if (!ts) return "";
    const d = new Date(ts * 1000);
    const pad = (x) => String(x).padStart(2, "0");
    return `${d.getMonth() + 1}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function filterKey(m) {
    if (["completed", "exists"].includes(m.state)) return "done";
    if (["failed", "no_resource"].includes(m.state)) return "failed";
    if (m.state === "idle") return "idle";
    return "sync";
  }

  // ---------- rendering ----------

  function renderTop() {
    const d = state.data;
    if (!d) return;
    const s = d.settings;
    $("#version").textContent = d.version ? `v${d.version}` : "";

    const douban = $("#douban-status");
    if (s.douban_user_id) {
      douban.textContent = `豆瓣：${s.douban_nickname || s.douban_user_id}`;
      douban.className = "pill ok";
      douban.title = s.douban_last_message || "";
    } else {
      douban.textContent = "豆瓣未设置";
      douban.className = "pill";
      douban.title = "";
    }

    const quark = $("#quark-status");
    if (s.quark_bound) {
      quark.textContent = `夸克：${s.quark_account || "已绑定"}`;
      quark.className = "pill ok";
    } else {
      quark.textContent = "夸克未绑定";
      quark.className = "pill warn";
    }

    const syncInfo = $("#sync-info");
    if (s.douban_user_id) {
      const parts = [];
      if (s.douban_last_sync) parts.push(`上次同步 ${formatTime(s.douban_last_sync)}`);
      if (s.douban_syncing) parts.push("正在同步…");
      if (s.douban_last_message) parts.push(s.douban_last_message);
      syncInfo.textContent = parts.join(" · ");
    } else {
      syncInfo.textContent = "点右上角「设置」填写豆瓣主页链接或 ID 后开始同步。";
    }

    $("#set-quark-state").textContent = s.quark_bound ? `已绑定：${s.quark_account || "夸克账号"}` : "未绑定";

    const syncAllBtn = $("#btn-sync-all");
    const candidates = syncAllCandidates();
    syncAllBtn.classList.toggle("hidden", !candidates.length);
    syncAllBtn.textContent = `一键加入同步列表（${candidates.length}）`;
    $("#btn-recheck-quark").classList.toggle("hidden", !(s.quark_bound && state.data.movies.length));
  }

  const KNOWN_STATES = ["completed", "exists", "transferring", "queued", "searching"];

  // 只有当夸克已绑定、且每部影片都已确认过是否在网盘中时，才允许一键加入同步列表
  function syncAllCandidates() {
    const d = state.data;
    const movies = d.movies;
    if (!d.settings.quark_bound || !movies.length) return [];
    const allKnown = movies.every((m) => KNOWN_STATES.includes(m.state) || Number(m.quark_checked_at || 0) > 0);
    if (!allKnown) return [];
    return movies.filter((m) => !m.in_sync && ["idle", "no_resource", "failed"].includes(m.state));
  }

  function renderFilters() {
    const movies = state.data.movies;
    const counts = { all: movies.length, sync: 0, done: 0, failed: 0, idle: 0 };
    for (const m of movies) counts[filterKey(m)] += 1;
    $("#filters").innerHTML = FILTERS.filter((f) => f.key === "all" || counts[f.key] > 0 || state.filter === f.key)
      .map(
        (f) =>
          `<button type="button" class="chip${state.filter === f.key ? " active" : ""}" data-action="filter" data-filter="${f.key}" role="tab">${f.label}<span class="num">${counts[f.key]}</span></button>`
      )
      .join("");
  }

  function detailHtml(m) {
    const lines = [];
    const msg = m.message || "";
    if (msg) {
      const isError = m.state === "failed";
      const cls = isError ? "row-detail error" : "row-detail";
      lines.push(`<div class="${cls}">${esc(msg)}</div>`);
    }
    if (m.resource_name && ["transferring", "completed"].includes(m.state)) {
      const info = [resLabel(m.resource_resolution), formatSize(m.resource_size)].filter(Boolean).join(" · ");
      lines.push(`<div class="row-detail">资源：${esc(m.resource_name)}${info ? `（${esc(info)}）` : ""}</div>`);
    }
    if (m.folder && ["transferring", "completed"].includes(m.state)) {
      lines.push(`<div class="row-detail">存放目录：${esc(m.folder)}</div>`);
    }
    return lines.join("");
  }

  function actionsHtml(m) {
    const id = esc(m.id);
    const btns = [];
    if (!m.in_sync && ["idle", "no_resource", "failed"].includes(m.state)) {
      btns.push(`<button type="button" class="btn btn-sm primary" data-action="movie-sync" data-id="${id}">加入同步列表</button>`);
    }
    if (m.in_sync) {
      btns.push(`<button type="button" class="btn btn-sm" data-action="movie-unsync" data-id="${id}">从同步列表删除</button>`);
    }
    if (["failed", "no_resource"].includes(m.state)) {
      btns.push(`<button type="button" class="btn btn-sm primary" data-action="movie-retry" data-id="${id}">重试</button>`);
    }
    if (!["completed", "exists"].includes(m.state)) {
      btns.push(`<button type="button" class="btn btn-sm" data-action="movie-check" data-id="${id}">查夸克</button>`);
    }
    return btns.join("");
  }

  function renderList() {
    const movies = state.data.movies;
    const kw = state.kw.trim().toLowerCase();
    const filtered = movies.filter((m) => {
      if (state.filter !== "all" && filterKey(m) !== state.filter) return false;
      if (kw) {
        const hay = `${m.title || ""} ${m.year || ""}`.toLowerCase();
        if (!hay.includes(kw)) return false;
      }
      return true;
    });
    const listEl = $("#list");
    const emptyEl = $("#empty");
    if (!filtered.length) {
      listEl.innerHTML = "";
      emptyEl.classList.remove("hidden");
      if (!movies.length) {
        emptyEl.textContent = state.data.settings.douban_user_id
          ? "豆瓣想看列表是空的，或者还没同步到数据。"
          : "还没有影片。先在右上角「设置」里填写豆瓣主页链接或 ID。";
      } else {
        emptyEl.textContent = kw ? `没有匹配“${state.kw.trim()}”的影片。` : "当前筛选下没有影片。";
      }
      return;
    }
    emptyEl.classList.add("hidden");
    listEl.innerHTML = filtered
      .map((m) => {
        const meta = STATES[m.state] || { label: m.state, cls: "grey" };
        const year = m.year ? `<span class="muted small">${esc(m.year)}</span>` : "";
        return `
          <li class="row">
            <div class="row-main">
              <div class="row-title">
                <strong>${esc(m.title)}</strong>
                ${year}
                <span class="badge ${meta.cls}">${esc(meta.label)}</span>
              </div>
              ${detailHtml(m)}
            </div>
            <div class="row-actions">${actionsHtml(m)}</div>
          </li>`;
      })
      .join("");
  }

  function render() {
    if (!state.data) return;
    renderTop();
    renderFilters();
    renderList();
  }

  async function load(force = false) {
    try {
      const data = await api("/api/state");
      const key = JSON.stringify([data.movies, data.settings, data.version, data.manual_tasks]);
      if (!force && key === state.lastKey) return;
      state.lastKey = key;
      state.data = data;
      render();
      if (!$("#settings-modal").classList.contains("hidden")) fillSettingsForm(false);
      if (!$("#search-modal").classList.contains("hidden")) renderManualTasks();
    } catch (err) {
      // 网络抖动时静默，下次轮询再试
    }
  }

  // ---------- settings ----------

  function fillSettingsForm(force = true) {
    const s = state.data?.settings;
    if (!s) return;
    if (force || document.activeElement !== $("#set-douban")) {
      $("#set-douban").value = s.douban_user_id || "";
    }
    if (force) {
      $("#set-root").value = s.root_dir || "/Cue影音";
      $("#set-pansou-url").value = s.pansou_url || "";
      $("#set-pansou-token").value = "";
      $("#set-pansou-token").placeholder = s.pansou_token_set ? "已设置，留空则不修改" : "没有就留空";
      $("#set-cookie").value = "";
    }
  }

  function openSettings() {
    fillSettingsForm(true);
    $("#settings-modal").classList.remove("hidden");
  }

  function closeSettings() {
    $("#settings-modal").classList.add("hidden");
  }

  async function saveSettings(btn) {
    const body = {
      douban: $("#set-douban").value.trim(),
      root_dir: $("#set-root").value.trim(),
      pansou_url: $("#set-pansou-url").value.trim(),
    };
    const token = $("#set-pansou-token").value.trim();
    if (token) body.pansou_token = token;
    await withBusy(btn, async () => {
      state.data = await api("/api/settings", { method: "POST", body });
      state.lastKey = "";
      render();
      fillSettingsForm(true);
      showToast("设置已保存");
    });
  }

  async function saveCookie(btn) {
    const cookie = $("#set-cookie").value.trim();
    if (!cookie) {
      showToast("请先粘贴 Cookie", true);
      return;
    }
    await withBusy(btn, async () => {
      const res = await api("/api/quark/cookie", { method: "POST", body: { cookie } });
      $("#set-cookie").value = "";
      await load(true);
      showToast(`已绑定夸克（${res.account}）`);
    });
  }

  async function logoutQuark(btn) {
    await withBusy(btn, async () => {
      await api("/api/quark/logout", { method: "POST" });
      await load(true);
      showToast("已解绑夸克");
    });
  }

  // ---------- QR login ----------

  function makeQrDataUrl(text) {
    if (typeof window.qrcode !== "function") return "";
    try {
      const qr = window.qrcode(0, "L");
      qr.addData(String(text || ""));
      qr.make();
      return qr.createDataURL(7, 2);
    } catch {
      return "";
    }
  }

  function stopQrPoll() {
    if (state.qrTimer) {
      clearTimeout(state.qrTimer);
      state.qrTimer = null;
    }
  }

  function setQrStatus(text) {
    $("#qr-status").textContent = text;
  }

  function closeQr() {
    stopQrPoll();
    state.qr = null;
    $("#qr-modal").classList.add("hidden");
  }

  async function startQr() {
    stopQrPoll();
    state.qr = null;
    $("#qr-img").classList.add("hidden");
    setQrStatus("正在获取二维码…");
    $("#qr-modal").classList.remove("hidden");
    try {
      const tok = await api("/api/quark/qr/start", { method: "POST" });
      const url = makeQrDataUrl(tok.login_url);
      if (!url) throw new Error("二维码组件加载失败，请刷新页面重试");
      state.qr = { token: tok.token, expiresAt: Date.now() + Number(tok.expires_in || 300) * 1000, done: false };
      $("#qr-img").src = url;
      $("#qr-img").classList.remove("hidden");
      setQrStatus("打开手机夸克 App 扫一扫");
      scheduleQrPoll();
    } catch (err) {
      setQrStatus(err.message || "无法获取二维码");
    }
  }

  function scheduleQrPoll() {
    stopQrPoll();
    if (!state.qr || state.qr.done) return;
    state.qrTimer = setTimeout(pollQrOnce, 1800);
  }

  async function pollQrOnce() {
    if (!state.qr || state.qr.done || state.qrPolling) return;
    if (Date.now() > state.qr.expiresAt) {
      setQrStatus("二维码已过期，请点击刷新");
      return;
    }
    state.qrPolling = true;
    const token = state.qr.token;
    try {
      const res = await api("/api/quark/qr/poll", { method: "POST", body: { token } });
      if (!state.qr || state.qr.token !== token) return;
      if (res.state === "confirmed") {
        state.qr.done = true;
        setQrStatus(`已绑定：${res.account}`);
        showToast(`已绑定夸克（${res.account}）`);
        await load(true);
        setTimeout(() => {
          if (state.qr && state.qr.done) closeQr();
        }, 800);
        return;
      }
      if (res.state === "expired") {
        setQrStatus(res.message || "二维码已过期，请点击刷新");
        return;
      }
      setQrStatus(res.message || "等待手机确认");
      scheduleQrPoll();
    } catch (err) {
      setQrStatus(err.message || "网络异常，稍后重试");
      scheduleQrPoll();
    } finally {
      state.qrPolling = false;
    }
  }

  // ---------- manual search ----------

  function openSearch() {
    $("#search-modal").classList.remove("hidden");
    renderManualResults();
    renderManualTasks();
    setTimeout(() => $("#manual-query").focus(), 0);
  }

  function closeSearch() {
    $("#search-modal").classList.add("hidden");
  }

  function renderManualResults() {
    const ul = $("#manual-results");
    const m = state.manual;
    $("#manual-status").textContent = m.status || "通过 PanSou 搜索夸克网盘资源，选一个点「转存」就会保存到存放目录。";
    if (!m.results.length) {
      ul.innerHTML = "";
      return;
    }
    ul.innerHTML = m.results
      .map((r, idx) => {
        const info = [resLabel(r.resolution), formatSize(r.size), r.year ? `${r.year}` : ""].filter(Boolean).join(" · ");
        return `
          <li class="manual-item">
            <div class="manual-item-main">
              <div class="manual-item-name">${esc(r.name || r.title)}</div>
              ${info ? `<div class="manual-item-meta">${esc(info)}</div>` : ""}
            </div>
            <button type="button" class="btn btn-sm primary" data-action="manual-transfer" data-idx="${idx}">转存</button>
          </li>`;
      })
      .join("");
  }

  function renderManualTasks() {
    const ul = $("#manual-tasks");
    const tasks = (state.data && state.data.manual_tasks) || [];
    if (!tasks.length) {
      ul.innerHTML = `<li class="muted small">还没有手动转存记录</li>`;
      return;
    }
    ul.innerHTML = tasks
      .map((t) => {
        const meta = STATES[t.state] || { label: t.state, cls: "grey" };
        const detail = t.message ? `<div class="manual-item-meta">${esc(t.message)}</div>` : "";
        return `
          <li class="manual-item">
            <div class="manual-item-main">
              <div class="manual-item-name">${esc(t.name || t.title)}</div>
              ${detail}
            </div>
            <span class="badge ${meta.cls}">${esc(meta.label)}</span>
          </li>`;
      })
      .join("");
  }

  async function manualSearch(btn) {
    const query = $("#manual-query").value.trim();
    if (!query) {
      state.manual.status = "请输入要搜索的资源名";
      renderManualResults();
      return;
    }
    await withBusy(btn, async () => {
      state.manual.query = query;
      state.manual.status = "正在搜索…";
      renderManualResults();
      try {
        const res = await api("/api/search", { method: "POST", body: { query } });
        state.manual.results = res.results || [];
        state.manual.status = state.manual.results.length
          ? `「${query}」找到 ${state.manual.results.length} 个资源`
          : `「${query}」没有找到夸克资源`;
      } catch (err) {
        state.manual.results = [];
        state.manual.status = err.message || "搜索失败";
      }
      renderManualResults();
    });
  }

  async function manualTransfer(btn) {
    const idx = Number(btn.dataset.idx);
    const r = state.manual.results[idx];
    if (!r) return;
    await withBusy(btn, async () => {
      const task = await api("/api/search/transfer", {
        method: "POST",
        body: { share_url: r.share_url, name: r.name || "", title: r.title || "", passcode: r.passcode || "" },
      });
      await load(true);
      if (task.state === "completed") {
        showToast("该资源已在夸克网盘入库");
      } else if (task.state === "transferring") {
        showToast("已提交转存，任务在后台进行");
      } else {
        showToast(task.message || "转存失败，请重试", true);
      }
      renderManualTasks();
    });
  }

  // ---------- actions ----------

  async function withBusy(btn, fn) {
    if (btn && btn.disabled) return;
    const old = btn ? btn.textContent : "";
    if (btn) {
      btn.disabled = true;
      btn.textContent = "处理中…";
    }
    try {
      await fn();
    } catch (err) {
      showToast(err.message || "操作失败", true);
    } finally {
      if (btn && btn.isConnected) {
        btn.disabled = false;
        btn.textContent = old;
      }
    }
  }

  async function syncDouban(btn) {
    await withBusy(btn, async () => {
      const res = await api("/api/douban/sync", { method: "POST" });
      await load(true);
      showToast(`已同步豆瓣想看：${res.count} 部`);
    });
  }

  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-action]");
    if (!btn) return;
    const action = btn.dataset.action;
    const id = btn.dataset.id;
    if (action === "filter") {
      state.filter = btn.dataset.filter;
      renderFilters();
      renderList();
    } else if (action === "open-search") {
      openSearch();
    } else if (action === "close-search") {
      closeSearch();
    } else if (action === "manual-search") {
      await manualSearch(btn);
    } else if (action === "manual-transfer") {
      await manualTransfer(btn);
    } else if (action === "open-settings") {
      openSettings();
    } else if (action === "close-settings") {
      closeSettings();
    } else if (action === "save-settings") {
      await saveSettings(btn);
    } else if (action === "save-cookie") {
      await saveCookie(btn);
    } else if (action === "quark-logout") {
      await logoutQuark(btn);
    } else if (action === "qr-bind") {
      startQr();
    } else if (action === "qr-refresh") {
      startQr();
    } else if (action === "close-qr") {
      closeQr();
    } else if (action === "recheck-quark") {
      await withBusy(btn, async () => {
        await api("/api/quark/recheck", { method: "POST" });
        await load(true);
        showToast("已重新开始检查夸克网盘");
      });
    } else if (action === "sync-all") {
      await withBusy(btn, async () => {
        const res = await api("/api/movies/sync-all", { method: "POST" });
        await load(true);
        showToast(`已加入同步列表：${res.count} 部`);
      });
    } else if (action === "movie-sync") {
      await withBusy(btn, async () => {
        await api(`/api/movies/${id}/sync`, { method: "POST" });
        await load(true);
        showToast("已加入同步列表，将自动搜索并转存");
      });
    } else if (action === "movie-unsync") {
      await withBusy(btn, async () => {
        await api(`/api/movies/${id}/sync`, { method: "DELETE" });
        await load(true);
        showToast("已从同步列表删除");
      });
    } else if (action === "movie-retry") {
      await withBusy(btn, async () => {
        await api(`/api/movies/${id}/retry`, { method: "POST" });
        await load(true);
        showToast("已重新排队");
      });
    } else if (action === "movie-check") {
      await withBusy(btn, async () => {
        const res = await api(`/api/movies/${id}/check-quark`, { method: "POST" });
        await load(true);
        showToast(res.found ? `夸克网盘已有：${res.path}` : "夸克网盘中未找到该资源", !res.found);
      });
    }
  });

  $("#btn-settings").addEventListener("click", openSettings);
  $("#btn-sync-douban").addEventListener("click", (e) => syncDouban(e.currentTarget));
  $("#search").addEventListener("input", (e) => {
    state.kw = e.target.value;
    renderList();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closeSettings();
      closeQr();
      closeSearch();
    } else if (e.key === "Enter" && e.target && e.target.id === "manual-query") {
      e.preventDefault();
      manualSearch($("#search-modal [data-action='manual-search']"));
    }
  });
  $("#search-modal").addEventListener("click", (e) => {
    if (e.target.id === "search-modal") closeSearch();
  });
  $("#settings-modal").addEventListener("click", (e) => {
    if (e.target.id === "settings-modal") closeSettings();
  });
  $("#qr-modal").addEventListener("click", (e) => {
    if (e.target.id === "qr-modal") closeQr();
  });

  load(true);
  setInterval(() => load(false), 3000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) load(false);
  });
})();
