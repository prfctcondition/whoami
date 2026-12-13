(() => {
  const state = {
    accounts: [],
    selectedId: null,
    search: "",
    skinSearch: "",
    skinSearchAuto: false,
    regionFilter: "ALL",
    statusFilter: "ALL",
    loginPollTimer: null,
    scanPollTimer: null,
    activeLoginId: null,
    isScanning: false,
    modalSkinAccountId: null,
    modalSkins: [],
    pendingDeleteId: null,
    isImporting: false,
    booted: false,
  };

  // Strictly monochrome status typography & contrast
  const STATUS_META = {
    OK: {
      label: "ok",
      cls: "bg-white/10 text-white border-white/25",
    },
    NEW: {
      label: "new",
      cls: "bg-transparent text-zinc-400 border-white/15 border-dashed",
    },
    BANNED: {
      label: "banned",
      cls: "bg-white text-black border-white tracking-wider",
    },
    "2FA_REQUIRED": {
      label: "2fa",
      cls: "bg-transparent text-zinc-200 border-white/40",
    },
    INVALID: {
      label: "invalid",
      cls: "bg-[#141417] text-zinc-500 border-white/10 line-through",
    },
    ERROR: {
      label: "error",
      cls: "bg-[#141417] text-zinc-300 border-zinc-500",
    },
  };

  const $ = (id) => document.getElementById(id);

  function api() {
    return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
  }

  let toastTimer = null;
  function showToast(msg, isError = false) {
    const el = $("toast");
    el.textContent = msg;
    el.className = `fixed bottom-4 right-4 z-50 px-4 py-2 rounded-xl text-[16px] shadow-2xl border ${
      isError
        ? "bg-white text-black border-white"
        : "bg-[#141417] text-zinc-100 border-white/20"
    }`;
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 3500);
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function statusBadgeHtml(status) {
    const meta = STATUS_META[status] || STATUS_META.NEW;
    return `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-[14px] leading-none border ${meta.cls}">${meta.label}</span>`;
  }

  function isBannedAccount(acc) {
    return acc.status === "BANNED" || (acc.ban_type && acc.ban_type !== "NONE");
  }

  function formatBanInline(acc) {
    if (!isBannedAccount(acc)) return "";
    if (acc.ban_type === "PERM") return "perm ban";
    if (acc.ban_until) return `temp ban · ${acc.ban_until}`;
    return "temp ban";
  }

  function formatBanDetail(acc) {
    if (!isBannedAccount(acc)) return "";
    if (acc.ban_type === "PERM") return "permanent ban";
    if (acc.ban_until) return `temp ban until ${acc.ban_until}`;
    return "temporary ban";
  }

  function formatRank(acc) {
    const tier = (acc.rank_tier || "UNRANKED").toUpperCase();
    if (tier === "UNRANKED" || tier === "NONE") {
      return `<span class="text-zinc-500">unranked</span>`;
    }
    const div = acc.rank_division ? ` ${acc.rank_division}` : "";
    const lp = Number(acc.rank_lp || 0);
    return `<span class="text-zinc-200">${escapeHtml(tier)}${escapeHtml(div)}</span> <span class="text-zinc-500 text-[15px]">${lp} lp</span>`;
  }

  function accountHasMatchingSkin(acc, query) {
    const q = String(query || "").trim().toLowerCase();
    if (!q || !acc || !Array.isArray(acc.skins)) return false;
    return acc.skins.some((s) => (s.name || "").toLowerCase().includes(q));
  }

  function applySmartSkinFilter(acc, { force = false } = {}) {
    if (!acc) return;
    const rawQuery = state.search.trim();

    if (!rawQuery) {
      if (force || state.skinSearchAuto) {
        state.skinSearch = "";
        state.skinSearchAuto = false;
        $("skinSearchInput").value = "";
      }
      return;
    }

    if (accountHasMatchingSkin(acc, rawQuery)) {
      if (force || state.skinSearchAuto || !state.skinSearch.trim()) {
        state.skinSearch = rawQuery;
        state.skinSearchAuto = true;
        $("skinSearchInput").value = rawQuery;
      }
    } else if (force || state.skinSearchAuto) {
      state.skinSearch = "";
      state.skinSearchAuto = false;
      $("skinSearchInput").value = "";
    }
  }

  // ------------------------------------------------------------------
  // Data Loading
  // ------------------------------------------------------------------
  async function loadAccounts() {
    const bridge = api();
    if (!bridge) return;
    let res;
    try {
      res = await bridge.list_accounts();
    } catch (error) {
      res = { ok: false, error: "failed to load accounts" };
    }
    if (!res.ok) {
      showToast(res.error || "failed to load accounts", true);
      return;
    }
    state.accounts = Array.isArray(res.data && res.data.accounts)
      ? res.data.accounts
      : [];
    renderFilters();
    renderAccounts();
    updateScanButton();
    if (state.selectedId !== null) {
      const stillExists = state.accounts.find((a) => a.id === state.selectedId);
      if (stillExists) {
        applySmartSkinFilter(stillExists);
        renderDetails(stillExists);
      } else {
        closeDetails();
      }
    }
  }

  function getFilteredAccounts() {
    const q = state.search.trim().toLowerCase();
    return state.accounts.filter((acc) => {
      if (state.regionFilter !== "ALL") {
        const reg = (acc.region || "—").toUpperCase();
        if (reg !== state.regionFilter) return false;
      }
      if (state.statusFilter !== "ALL" && acc.status !== state.statusFilter) {
        return false;
      }
      if (!q) return true;
      if ((acc.riot_id || "").toLowerCase().includes(q)) return true;
      if ((acc.username || "").toLowerCase().includes(q)) return true;
      if (Array.isArray(acc.skins)) {
        return acc.skins.some((s) => (s.name || "").toLowerCase().includes(q));
      }
      return false;
    });
  }

  function updateScanButton() {
    const btn = $("btnStartScan");
    const bridge = api();
    if (!bridge || typeof bridge.start_scan !== "function") {
      btn.classList.add("hidden");
      return;
    }
    btn.classList.remove("hidden");
    const newCount = state.accounts.filter((a) => a.status === "NEW").length;
    btn.textContent = newCount > 0 ? `scan new (${newCount})` : "scan new";
    btn.disabled = state.isScanning || newCount === 0;
    btn.classList.toggle("opacity-40", btn.disabled);
    btn.classList.toggle("cursor-not-allowed", btn.disabled);
  }

  // ------------------------------------------------------------------
  // Rendering
  // ------------------------------------------------------------------
  function renderFilters() {
    $("totalCountBadge").textContent = state.accounts.length;
    const sessionsCount = state.accounts.filter((a) => a.has_session).length;
    $("sessionCountText").textContent = `sessions: ${sessionsCount}`;

    // Regions
    const regions = new Set(["ALL"]);
    state.accounts.forEach((a) => {
      if (a.region) regions.add(a.region.toUpperCase());
    });
    const regionContainer = $("regionFilters");
    regionContainer.innerHTML = Array.from(regions)
      .map((reg) => {
        const active = state.regionFilter === reg;
        const label = reg === "ALL" ? "all" : reg.toLowerCase();
        return `<button data-region="${escapeHtml(reg)}" class="px-2.5 py-0.5 rounded-full text-[15px] transition border ${
          active
            ? "bg-white text-black border-white"
            : "bg-[#141417] text-zinc-400 border-white/10 hover:text-white hover:border-white/25"
        }">${escapeHtml(label)}</button>`;
      })
      .join("");

    regionContainer.querySelectorAll("button").forEach((btn) => {
      btn.onclick = () => {
        state.regionFilter = btn.dataset.region;
        renderFilters();
        renderAccounts();
      };
    });

    // Statuses
    const statuses = ["ALL", "OK", "NEW", "BANNED", "2FA_REQUIRED", "INVALID", "ERROR"];
    const statusContainer = $("statusFilters");
    statusContainer.innerHTML = statuses
      .map((st) => {
        const count =
          st === "ALL"
            ? state.accounts.length
            : state.accounts.filter((a) => a.status === st).length;
        if (st !== "ALL" && count === 0) return "";
        const active = state.statusFilter === st;
        const label = st === "ALL" ? "all statuses" : (STATUS_META[st]?.label || st.toLowerCase());
        return `<button data-status="${st}" class="w-full flex items-center justify-between px-2.5 py-1 rounded-xl text-[16px] transition ${
          active
            ? "bg-white/10 text-white"
            : "text-zinc-400 hover:bg-white/[0.04] hover:text-zinc-200"
        }">
          <span>${label}</span>
          <span class="text-[15px] text-zinc-500">${count}</span>
        </button>`;
      })
      .join("");

    statusContainer.querySelectorAll("button").forEach((btn) => {
      btn.onclick = () => {
        state.statusFilter = btn.dataset.status;
        renderFilters();
        renderAccounts();
      };
    });
  }

  function renderAccounts() {
    const list = getFilteredAccounts();
    $("visibleCount").textContent = list.length;

    const container = $("accountsList");
    const empty = $("emptyState");

    if (list.length === 0) {
      container.innerHTML = "";
      empty.classList.remove("hidden");
      empty.classList.add("flex");
      return;
    }

    empty.classList.add("hidden");
    empty.classList.remove("flex");

    container.innerHTML = list
      .map((acc) => {
        const isSelected = state.selectedId === acc.id;
        const isLoggingIn = state.activeLoginId === acc.id;
        const skinsCount = Array.isArray(acc.skins) ? acc.skins.length : 0;
        const riotDisplay = acc.riot_id || acc.username;
        const hasRiotId = Boolean(acc.riot_id);
        const subLogin = hasRiotId ? acc.username : "not scanned";
        const banInline = formatBanInline(acc);
        const banned = isBannedAccount(acc);

        return `
          <div
            data-id="${acc.id}"
            class="account-row ${isLoggingIn ? "is-active-login" : ""} grid grid-cols-[minmax(190px,1.5fr)_68px_146px_142px_64px_126px] gap-2 items-center px-4 py-2 cursor-pointer transition-colors ${
              isSelected ? "bg-white/[0.08]" : "hover:bg-white/[0.03]"
            }"
          >
            <div class="min-w-0">
              <div class="flex items-center gap-2">
                <span class="preserve-case text-[19px] leading-tight truncate ${banned ? "text-zinc-400 line-through" : "text-white"}">${escapeHtml(riotDisplay)}</span>
                ${acc.has_session ? `<span class="w-1.5 h-1.5 rounded-full bg-white shrink-0" title="saved session (instant sign in)"></span>` : ""}
              </div>
              <div class="flex items-center gap-2 text-[14px] leading-tight truncate mt-0.5">
                <span class="${hasRiotId ? "preserve-case " : ""}text-zinc-500 truncate">${escapeHtml(subLogin)}</span>
                ${banInline ? `<span class="text-zinc-200 border border-white/25 px-1.5 rounded shrink-0">${escapeHtml(banInline)}</span>` : ""}
              </div>
            </div>

            <div class="text-[17px] text-zinc-300">${escapeHtml(acc.region || "—")}</div>

            <div class="text-[17px] truncate">${formatRank(acc)}</div>

            <div class="text-[15px] leading-4" title="lvl ${Number(acc.level || 0)} · be ${Number(acc.blue_essence || 0).toLocaleString()} · rp ${Number(acc.riot_points || 0).toLocaleString()}">
              <div class="truncate"><span class="text-zinc-500">lvl</span> <span class="text-zinc-200">${Number(acc.level || 0)}</span></div>
              <div class="truncate">
                <span class="text-zinc-200">${Number(acc.blue_essence || 0).toLocaleString()}</span>
                <span class="text-zinc-600">/</span>
                <span class="text-zinc-400">${Number(acc.riot_points || 0).toLocaleString()}</span>
              </div>
            </div>

            <div class="text-[17px] text-zinc-300">
              <button
                data-skins-id="${acc.id}"
                class="min-w-8 rounded-md px-1.5 py-0.5 text-left text-zinc-300 transition hover:bg-white/10 hover:text-white"
                title="view skins"
              >${skinsCount}</button>
            </div>

            <div class="relative flex items-center justify-end h-7">
              <div class="status-slot">
                ${statusBadgeHtml(acc.status)}
              </div>
              <button
                data-login-id="${acc.id}"
                class="hover-login-btn h-7 px-3.5 rounded-full text-[16px] leading-none transition whitespace-nowrap ${
                  isLoggingIn
                    ? "bg-zinc-800 text-zinc-300 border border-white/15 cursor-wait"
                    : "bg-white text-black hover:bg-zinc-200"
                }"
              >${isLoggingIn ? "signing in..." : "sign in"}</button>
            </div>
          </div>
        `;
      })
      .join("");

    container.querySelectorAll(".account-row").forEach((row) => {
      const id = Number(row.dataset.id);
      row.onclick = (e) => {
        const loginBtn = e.target.closest("[data-login-id]");
        if (loginBtn) {
          e.stopPropagation();
          triggerLogin(id);
          return;
        }
        const skinsBtn = e.target.closest("[data-skins-id]");
        if (skinsBtn) {
          e.stopPropagation();
          const acc = state.accounts.find((a) => a.id === id);
          if (acc) openSkinsModal(acc);
          return;
        }
        const acc = state.accounts.find((a) => a.id === id);
        if (acc) openDetails(acc);
      };
    });
  }

  // ------------------------------------------------------------------
  // Right Details Panel
  // ------------------------------------------------------------------
  function openDetails(acc) {
    state.selectedId = acc.id;
    applySmartSkinFilter(acc, { force: true });
    $("detailsPanel").classList.remove("hidden");
    $("detailsPanel").classList.add("flex");
    renderDetails(acc);
    renderAccounts();
  }

  function closeDetails() {
    state.selectedId = null;
    state.skinSearch = "";
    state.skinSearchAuto = false;
    $("skinSearchInput").value = "";
    $("detailsPanel").classList.add("hidden");
    $("detailsPanel").classList.remove("flex");
    renderAccounts();
  }

  function renderDetails(acc) {
    $("detailRiotId").textContent = acc.riot_id || acc.username;
    $("detailUsername").textContent = acc.username;
    $("detailStatusBadge").innerHTML = statusBadgeHtml(acc.status);
    $("detailLevel").textContent = acc.level || 0;
    $("detailBE").textContent = Number(acc.blue_essence || 0).toLocaleString();
    $("detailRP").textContent = Number(acc.riot_points || 0).toLocaleString();

    const banRow = $("detailBanRow");
    const banDetail = formatBanDetail(acc);
    if (banDetail) {
      banRow.classList.remove("hidden");
      banRow.textContent = banDetail;
    } else {
      banRow.classList.add("hidden");
      banRow.textContent = "";
    }

    $("detailLoginBtn").onclick = () => triggerLogin(acc.id);
    $("detailDeleteBtn").onclick = () => openDeleteModal(acc.id, acc.username);

    renderSkinsList(acc.skins || []);
  }

  function renderSkinsList(skins) {
    $("detailSkinsCount").textContent = skins.length;
    const q = state.skinSearch.trim().toLowerCase();
    const filtered = q
      ? skins.filter((s) => (s.name || "").toLowerCase().includes(q))
      : skins;

    const listEl = $("detailSkinsList");
    if (filtered.length === 0) {
      listEl.innerHTML = `<div class="text-center text-zinc-600 py-6 text-[15px]">no skins</div>`;
      return;
    }

    listEl.innerHTML = filtered
      .map(
        (s) => `
        <div class="px-2.5 py-1 rounded-lg hover:bg-white/[0.05] text-zinc-300 truncate" title="${escapeHtml(s.name)}">
          ${escapeHtml(s.name)}
        </div>`
      )
      .join("");
  }

  function openSkinsModal(acc) {
    state.modalSkinAccountId = acc.id;
    state.modalSkins = Array.isArray(acc.skins) ? acc.skins : [];
    $("skinsModalTitle").textContent = acc.riot_id || acc.username || "account";
    $("skinsModalSearch").value = "";
    renderModalSkins();
    $("skinsModal").classList.remove("hidden");
    $("skinsModalSearch").focus();
  }

  function closeSkinsModal() {
    $("skinsModal").classList.add("hidden");
    state.modalSkinAccountId = null;
    state.modalSkins = [];
  }

  function renderModalSkins() {
    const query = $("skinsModalSearch").value.trim().toLowerCase();
    const filtered = query
      ? state.modalSkins.filter((skin) =>
          (skin.name || "").toLowerCase().includes(query)
        )
      : state.modalSkins;

    $("skinsModalCount").textContent =
      `${filtered.length} / ${state.modalSkins.length} skins`;

    const listEl = $("skinsModalList");
    if (filtered.length === 0) {
      listEl.innerHTML = `<div class="text-center text-zinc-600 py-10 text-[16px]">${
        state.modalSkins.length === 0
          ? "no skins recorded for this account"
          : "no matching skins"
      }</div>`;
      return;
    }

    listEl.innerHTML = filtered
      .map(
        (skin) => `
        <div class="flex items-center justify-between gap-3 px-3 py-1.5 rounded-lg hover:bg-white/[0.05]">
          <span class="min-w-0 truncate text-zinc-300" title="${escapeHtml(skin.name)}">${escapeHtml(skin.name)}</span>
          <span class="shrink-0 text-[14px] text-zinc-600">#${Number(skin.id || 0)}</span>
        </div>`
      )
      .join("");
  }

  function openDeleteModal(accountId, username) {
    state.pendingDeleteId = accountId;
    const labelHtml = username
      ? `<span class="preserve-case text-white">${escapeHtml(username)}</span>`
      : "this account";
    $("deleteModalText").innerHTML =
      `remove ${labelHtml} from local storage? this cannot be undone.`;
    $("deleteModal").classList.remove("hidden");
  }

  function closeDeleteModal() {
    $("deleteModal").classList.add("hidden");
    state.pendingDeleteId = null;
  }

  // ------------------------------------------------------------------
  // Banners & Actions
  // ------------------------------------------------------------------
  function showBanner(text, showStop = false) {
    $("activityBanner").classList.remove("hidden");
    $("activityText").textContent = text;
    $("btnStopScan").classList.toggle("hidden", !showStop);
  }

  function hideBanner() {
    $("activityBanner").classList.add("hidden");
  }

  async function triggerLogin(accountId) {
    const bridge = api();
    if (!bridge) return;
    let res;
    try {
      res = await bridge.login_account(accountId);
    } catch (error) {
      res = { ok: false, error: "failed to start sign-in" };
    }
    if (!res.ok) {
      showToast(res.error || "failed to start sign-in", true);
      return;
    }
    state.activeLoginId = accountId;
    showBanner(res.data.message || "signing in...");
    renderAccounts();
    startLoginPolling();
  }

  function startLoginPolling() {
    clearInterval(state.loginPollTimer);
    state.loginPollTimer = setInterval(async () => {
      const bridge = api();
      if (!bridge) return;
      let res;
      try {
        res = await bridge.get_login_status();
      } catch (error) {
        res = { ok: false, error: "failed to read sign-in status" };
      }
      if (!res.ok) {
        clearInterval(state.loginPollTimer);
        state.activeLoginId = null;
        hideBanner();
        renderAccounts();
        showToast(res.error || "failed to read sign-in status", true);
        return;
      }
      const st = res.data;
      if (st.running) {
        showBanner(st.message || "signing in...");
      } else {
        clearInterval(state.loginPollTimer);
        state.activeLoginId = null;
        hideBanner();
        showToast(st.message || "done", st.result !== "OK");
        await loadAccounts();
      }
    }, 1000);
  }

  async function triggerScan(accountIds = null) {
    const bridge = api();
    if (!bridge || typeof bridge.start_scan !== "function") return;

    let res;
    try {
      res = Array.isArray(accountIds) && accountIds.length > 0
        ? await bridge.start_scan(accountIds)
        : await bridge.start_scan();
    } catch (error) {
      res = { ok: false, error: "failed to start scan" };
    }
    if (!res.ok) {
      showToast(res.error || "failed to start scan", true);
      return;
    }
    state.isScanning = true;
    updateScanButton();
    showBanner((res.data && res.data.message) || "scanning accounts...", true);
    startScanPolling();
  }

  function startScanPolling() {
    clearInterval(state.scanPollTimer);
    state.scanPollTimer = setInterval(async () => {
      const bridge = api();
      if (!bridge || typeof bridge.get_scan_status !== "function") return;
      let res;
      try {
        res = await bridge.get_scan_status();
      } catch (error) {
        return;
      }
      if (!res.ok) return;
      const st = res.data;
      if (st.running) {
        state.isScanning = true;
        updateScanButton();
        showBanner(st.message || "scanning...", true);
        await loadAccounts();
      } else {
        clearInterval(state.scanPollTimer);
        state.isScanning = false;
        hideBanner();
        updateScanButton();
        showToast(st.message || "scan complete");
        await loadAccounts();
      }
    }, 1500);
  }

  async function confirmDelete() {
    const accountId = state.pendingDeleteId;
    if (accountId === null) return;
    const bridge = api();
    if (!bridge) return;

    const button = $("confirmDeleteBtn");
    button.disabled = true;
    button.textContent = "deleting...";
    try {
      const res = await bridge.delete_account(accountId);
      if (!res.ok) {
        showToast(res.error || "delete failed", true);
        return;
      }
      closeDeleteModal();
      if (state.selectedId === accountId) closeDetails();
      showToast(res.data.message || "account deleted");
      await loadAccounts();
    } finally {
      button.disabled = false;
      button.textContent = "delete";
    }
  }

  // ------------------------------------------------------------------
  // Frameless Title Bar Wiring
  // ------------------------------------------------------------------
  function initTitleBar(bridge) {
    const titleBar = $("titleBar");
    if (titleBar) {
      // Prevent pywebview-drag-region from hijacking text selection/clicks on interactive children
      titleBar.querySelectorAll(".no-drag").forEach((el) => {
        el.addEventListener("mousedown", (e) => e.stopPropagation());
      });

      if (typeof bridge.toggle_maximize_window === "function") {
        titleBar.addEventListener("dblclick", (e) => {
          if (e.target.closest(".no-drag, button, input, a, textarea")) return;
          bridge.toggle_maximize_window();
        });
      }
    }

    if (typeof bridge.close_window === "function") {
      $("windowControls").classList.remove("hidden");
      $("windowControls").classList.add("flex");
      $("winMin").onclick = () => {
        if (typeof bridge.minimize_window === "function") {
          bridge.minimize_window();
        }
      };
      $("winMax").onclick = () => {
        if (typeof bridge.toggle_maximize_window === "function") {
          bridge.toggle_maximize_window();
        }
      };
      $("winClose").onclick = () => bridge.close_window();
    }
  }

  // ------------------------------------------------------------------
  // Boot & Listeners
  // ------------------------------------------------------------------
  async function boot() {
    if (state.booted) return;
    const bridge = api();
    if (!bridge) {
      showToast("python api bridge unavailable", true);
      return;
    }
    state.booted = true;

    initTitleBar(bridge);

    if (typeof bridge.start_scan === "function") {
      $("btnStartScan").onclick = () => triggerScan(null);
      $("btnStopScan").onclick = async () => {
        if (typeof bridge.stop_scan === "function") {
          const res = await bridge.stop_scan();
          if (res && res.ok && res.data && res.data.message) {
            showBanner(res.data.message, false);
          }
        }
      };
    }

    await loadAccounts();

    if (typeof bridge.get_scan_status === "function") {
      try {
        const scanRes = await bridge.get_scan_status();
        if (scanRes && scanRes.ok && scanRes.data && scanRes.data.running) {
          state.isScanning = true;
          updateScanButton();
          showBanner(scanRes.data.message || "scanning...", true);
          startScanPolling();
        }
      } catch (error) {
        // Ignore initial scan probe errors
      }
    }
  }

  function handleMainSearchChange(value) {
    state.search = value;
    $("clearSearchBtn").classList.toggle("hidden", !state.search);
    renderAccounts();
    if (state.selectedId !== null) {
      const selectedAcc = state.accounts.find((a) => a.id === state.selectedId);
      if (selectedAcc) {
        applySmartSkinFilter(selectedAcc);
        renderSkinsList(selectedAcc.skins || []);
      }
    }
  }

  $("searchInput").addEventListener("input", (e) => {
    handleMainSearchChange(e.target.value);
  });

  $("clearSearchBtn").onclick = () => {
    $("searchInput").value = "";
    handleMainSearchChange("");
  };

  $("skinSearchInput").addEventListener("input", (e) => {
    state.skinSearch = e.target.value;
    state.skinSearchAuto = false;
    const acc = state.accounts.find((a) => a.id === state.selectedId);
    if (acc) renderSkinsList(acc.skins || []);
  });

  $("closeDetailsBtn").onclick = closeDetails;

  $("btnRefreshCurrent").onclick = async () => {
    const bridge = api();
    if (!bridge) return;
    const button = $("btnRefreshCurrent");
    button.disabled = true;
    showBanner("syncing data from open riot/league client...");
    try {
      let res;
      try {
        res = await bridge.update_current_account(state.selectedId);
      } catch (error) {
        res = { ok: false, error: "failed to sync current client" };
      }
      if (!res.ok) {
        showToast(res.error || "sync failed", true);
        return;
      }
      showToast(res.data.message || "account synced");
      await loadAccounts();
    } finally {
      hideBanner();
      button.disabled = false;
    }
  };

  // Import Modal
  function hasValidImportLines(text) {
    return String(text || "")
      .split(/\r?\n/)
      .some((rawLine) => {
        const line = rawLine.trim();
        if (!line) return false;
        const colon = line.indexOf(":");
        if (colon <= 0) return false;
        const username = line.slice(0, colon).trim();
        const password = line.slice(colon + 1).trim();
        return Boolean(username && password);
      });
  }

  function showImportError(message) {
    const resultEl = $("importResultMsg");
    resultEl.textContent = message;
    resultEl.className =
      "text-[16px] mb-3 px-3 py-2 rounded-xl bg-white/10 text-white border border-white/25";
    resultEl.classList.remove("hidden");
  }

  function hideImportError() {
    const resultEl = $("importResultMsg");
    resultEl.textContent = "";
    resultEl.classList.add("hidden");
  }

  const closeImport = () => {
    if (state.isImporting) return;
    $("importModal").classList.add("hidden");
    hideImportError();
  };

  async function submitImport(scanAfter = false) {
    if (state.isImporting) return;
    const bridge = api();
    if (!bridge) return;

    const textarea = $("importTextarea");
    const text = textarea.value;
    hideImportError();

    if (!text.trim()) {
      showImportError("paste at least one login:password line.");
      textarea.focus();
      return;
    }

    if (!hasValidImportLines(text)) {
      showImportError("no valid login:password lines found.");
      textarea.focus();
      return;
    }

    const importBtn = $("confirmImportBtn");
    const scanBtn = $("confirmImportScanBtn");
    const cancelBtn = $("cancelImportBtn");
    state.isImporting = true;
    importBtn.disabled = true;
    scanBtn.disabled = true;
    cancelBtn.disabled = true;
    if (scanAfter) {
      scanBtn.textContent = "starting...";
    } else {
      importBtn.textContent = "importing...";
    }

    let importedData = null;
    try {
      let res;
      try {
        res = await bridge.import_accounts(text);
      } catch (error) {
        res = { ok: false, error: "import failed" };
      }

      if (!res || !res.ok) {
        const errorMsg = (res && res.error) || "import failed";
        showImportError(errorMsg);
        showToast(errorMsg, true);
        return;
      }

      importedData = res.data || { added: 0, skipped: 0, added_ids: [] };
      textarea.value = "";
      $("importModal").classList.add("hidden");
      hideImportError();
    } finally {
      state.isImporting = false;
      importBtn.disabled = false;
      scanBtn.disabled = false;
      cancelBtn.disabled = false;
      importBtn.textContent = "import";
      scanBtn.textContent = "scan now";
    }

    const added = Number(importedData.added || 0);
    const skipped = Number(importedData.skipped || 0);
    const addedIds = Array.isArray(importedData.added_ids)
      ? importedData.added_ids
      : [];

    await loadAccounts();

    if (scanAfter) {
      if (addedIds.length > 0 && typeof bridge.start_scan === "function") {
        showToast(
          skipped > 0
            ? `imported ${added} (${skipped} skipped)`
            : `imported ${added}`
        );
        await triggerScan(addedIds);
      } else if (added === 0) {
        showToast("no new accounts to scan (all logins already exist)", true);
      } else {
        showToast("scan is unavailable", true);
      }
      return;
    }

    showToast(
      skipped > 0
        ? `imported ${added} (${skipped} skipped)`
        : `imported ${added}`
    );
  }

  $("btnImport").onclick = () => {
    $("importTextarea").value = "";
    hideImportError();
    const bridge = api();
    const canScan = Boolean(bridge && typeof bridge.start_scan === "function");
    $("confirmImportScanBtn").classList.toggle("hidden", !canScan);
    $("importModal").classList.remove("hidden");
    $("importTextarea").focus();
  };
  $("importTextarea").addEventListener("input", hideImportError);
  $("closeImportModal").onclick = closeImport;
  $("cancelImportBtn").onclick = closeImport;
  $("confirmImportBtn").onclick = () => submitImport(false);
  $("confirmImportScanBtn").onclick = () => submitImport(true);

  // Skins modal
  $("closeSkinsModal").onclick = closeSkinsModal;
  $("skinsModalSearch").addEventListener("input", renderModalSkins);
  $("skinsModal").addEventListener("click", (event) => {
    if (event.target === $("skinsModal")) closeSkinsModal();
  });

  // Delete confirmation modal
  $("cancelDeleteBtn").onclick = closeDeleteModal;
  $("confirmDeleteBtn").onclick = confirmDelete;
  $("deleteModal").addEventListener("click", (event) => {
    if (event.target === $("deleteModal")) closeDeleteModal();
  });

  $("importModal").addEventListener("click", (event) => {
    if (event.target === $("importModal")) closeImport();
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    if (!$("skinsModal").classList.contains("hidden")) {
      closeSkinsModal();
    } else if (!$("deleteModal").classList.contains("hidden")) {
      closeDeleteModal();
    } else if (!$("importModal").classList.contains("hidden")) {
      closeImport();
    }
  });

  window.addEventListener("pywebviewready", boot);
  if (window.pywebview && window.pywebview.api) {
    boot();
  }
})();