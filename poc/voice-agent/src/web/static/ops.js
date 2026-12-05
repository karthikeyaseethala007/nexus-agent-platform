(() => {
  "use strict";

  const state = {
    token: "",
    summary: null,
  };

  function el(id) {
    return document.getElementById(id);
  }

  function showFeedback(message, kind) {
    const banner = el("feedback-banner");
    banner.textContent = message;
    banner.className = "feedback-banner " + (kind === "error" ? "error" : "success");
    banner.hidden = false;
  }

  function clearFeedback() {
    const banner = el("feedback-banner");
    banner.hidden = true;
    banner.textContent = "";
  }

  function resetToUnauthenticated(statusText) {
    state.token = "";
    state.summary = null;
    el("bearer-token").value = "";
    el("identity-status").textContent = statusText || "Not authenticated";
    el("btn-disconnect").disabled = true;
    el("btn-refresh-ops").disabled = true;
    renderUnavailable("ops-health", statusText || "Disconnected.");
    renderUnavailable("ops-agents-sessions", statusText || "Disconnected.");
    renderUnavailable("ops-executions", statusText || "Disconnected.");
    renderUnavailable("ops-workers", statusText || "Disconnected.");
    renderUnavailable("ops-usage", statusText || "Disconnected.");
    renderUnavailable("ops-onboarding", statusText || "Disconnected.");
    renderUnavailable("ops-errors", statusText || "Disconnected.");
    renderUnavailable("ops-backup", statusText || "Disconnected.");
  }

  async function apiFetch(path) {
    if (!state.token) {
      throw new Error("Please enter a valid Bearer JWT and click Connect.");
    }
    const headers = { Authorization: "Bearer " + state.token };
    const resp = await fetch(path, { method: "GET", headers });
    const data = await resp.json().catch(() => ({}));
    if (resp.status === 401) {
      resetToUnauthenticated("Session expired / Unauthorized (401)");
      const detail = data && data.detail ? data.detail : {};
      throw new Error(detail.message || "Authentication expired or invalid (401).");
    }
    if (!resp.ok) {
      const detail = data && data.detail ? data.detail : {};
      const msg = detail.message || data.message || resp.statusText || "Request failed";
      const err = new Error(msg);
      err.status = resp.status;
      throw err;
    }
    return data;
  }

  function kvList(rows) {
    const wrap = document.createElement("div");
    wrap.className = "ops-kv-list";
    rows.forEach(([k, v]) => {
      const row = document.createElement("div");
      row.className = "ops-kv-row";
      const ks = document.createElement("span");
      ks.textContent = k;
      const vs = document.createElement("strong");
      vs.textContent = String(v);
      row.appendChild(ks);
      row.appendChild(vs);
      wrap.appendChild(row);
    });
    return wrap;
  }

  function renderUnavailable(containerId, reason) {
    const box = el(containerId);
    box.textContent = "";
    const msg = document.createElement("div");
    msg.className = "state-box";
    msg.textContent = "UNAVAILABLE: " + (reason || "Data source unavailable.");
    box.appendChild(msg);
  }

  function renderSummary(data) {
    // 1. Health
    const hBox = el("ops-health");
    hBox.textContent = "";
    const h = data.health || {};
    hBox.appendChild(
      kvList([
        ["Control Plane", h.control_plane || "unknown"],
        ["Database Connected", h.database_connected ? "YES" : "NO"],
        ["Revocation Store", h.revocation_store_ready ? "READY" : "UNAVAILABLE"],
        ["KMS", h.kms_ready ? "READY" : "UNAVAILABLE"],
        ["Strict Mode", h.strict_mode ? "ENABLED" : "DISABLED"],
      ])
    );

    // 2. Agents & Sessions
    if (!data.agents || !data.agents.available) {
      renderUnavailable("ops-agents-sessions", data.agents && data.agents.reason);
    } else {
      const asBox = el("ops-agents-sessions");
      asBox.textContent = "";
      const a = data.agents;
      const s = data.sessions || {};
      asBox.appendChild(
        kvList([
          ["Agents (Total)", a.total],
          ["Agents Enabled / Disabled / Revoked", `${a.enabled} / ${a.disabled} / ${a.revoked}`],
          ["Active Text Sessions", s.available ? s.active : "UNAVAILABLE"],
          ["Completed Sessions", s.available ? s.completed : "UNAVAILABLE"],
          ["Failed / Reclaimed Sessions", s.available ? s.failed_or_reclaimed : "UNAVAILABLE"],
        ])
      );
    }

    // 3. Executions & Approvals
    if (!data.executions || !data.executions.available) {
      renderUnavailable("ops-executions", data.executions && data.executions.reason);
    } else {
      const exBox = el("ops-executions");
      exBox.textContent = "";
      const ex = data.executions;
      exBox.appendChild(
        kvList([
          ["Pending Human Approval", ex.pending_approval],
          ["Approved & Pending Execution", ex.pending_execution],
          ["Executing", ex.executing],
          ["COMMITTED", ex.committed],
          ["FAILED", ex.failed],
          ["UNKNOWN (Reconciliation Required)", ex.unknown],
          ["EXPIRED / REJECTED", `${ex.expired} / ${ex.rejected}`],
        ])
      );
    }

    // 4. Workers
    if (!data.workers || !data.workers.available) {
      renderUnavailable("ops-workers", data.workers && data.workers.reason);
    } else {
      const wBox = el("ops-workers");
      wBox.textContent = "";
      const w = data.workers;
      const sc = w.state_counts || {};
      wBox.appendChild(
        kvList([
          ["Registered Workers", w.registered_workers],
          ["HEALTHY / DRAINING / UNHEALTHY / STOPPED", `${sc.HEALTHY || 0} / ${sc.DRAINING || 0} / ${sc.UNHEALTHY || 0} / ${sc.STOPPED || 0}`],
          ["Active Sessions / Total Capacity", `${w.active_sessions} / ${w.total_capacity}`],
          ["Utilization %", `${w.utilization_pct}%`],
        ])
      );
      if (Array.isArray(w.workers) && w.workers.length > 0) {
        const list = document.createElement("div");
        list.className = "ops-list";
        w.workers.forEach((wk) => {
          const item = document.createElement("div");
          item.className = "ops-item";
          const hb = wk.last_heartbeat_at ? new Date(wk.last_heartbeat_at * 1000).toLocaleString() : "-";
          item.textContent = `${wk.worker_id} [${wk.lifecycle_state}] · ${wk.active_sessions}/${wk.max_capacity} · HB: ${hb}`;
          list.appendChild(item);
        });
        wBox.appendChild(list);
      }
    }

    // 5. Usage & Cost
    if (!data.usage || !data.usage.available) {
      renderUnavailable("ops-usage", data.usage && data.usage.reason);
    } else {
      const uBox = el("ops-usage");
      uBox.textContent = "";
      const u = data.usage;
      uBox.appendChild(
        kvList([
          ["Total Recorded Requests", u.total_requests],
          ["Total Tokens (Prompt / Cached / Completion)", `${u.total_tokens} (${u.total_prompt_tokens} / ${u.total_cached_tokens} / ${u.total_completion_tokens})`],
          ["Recorded Cost (USD)", "$" + Number(u.recorded_cost_usd || 0).toFixed(6)],
          ["Failed / Incomplete Reservations", u.failed_or_incomplete_reservations],
          ["Unknown / Unreconciled Reservations", u.unknown_or_unreconciled_reservations],
          ["Missing Usage Records (Not Zero Cost)", u.missing_usage_records],
        ])
      );
    }

    // 6. Onboarding Readiness
    const ob = data.onboarding || {};
    if (ob.available === false) {
      renderUnavailable("ops-onboarding", "Onboarding data unavailable.");
    } else {
      const oBox = el("ops-onboarding");
      oBox.textContent = "";
      const provs = (ob.configured_providers || []).map((p) => p.provider).join(", ") || "None";
      const models = (ob.configured_models || []).map((m) => `${m.model_id} (${m.credential_mode}${m.enabled ? "" : ", disabled"})`).join(", ") || "None";
      oBox.appendChild(
        kvList([
          ["Configured Provider Credentials (Metadata Only)", provs],
          ["Configured Tenant Models", models],
          ["Has Enabled Agent", ob.has_enabled_agent ? "YES" : "NO"],
        ])
      );
      (ob.warnings || []).forEach((wText) => {
        const wEl = document.createElement("div");
        wEl.className = "ops-warn";
        wEl.textContent = wText;
        oBox.appendChild(wEl);
      });
    }

    // 7. Errors & UNKNOWN Executions
    const eBox = el("ops-errors");
    eBox.textContent = "";
    const errs = Array.isArray(data.errors) ? data.errors : [];
    if (errs.length === 0) {
      const ok = document.createElement("div");
      ok.className = "state-box";
      ok.textContent = "No recent operational errors recorded for this tenant.";
      eBox.appendChild(ok);
    } else {
      const list = document.createElement("div");
      list.className = "ops-list";
      errs.forEach((er) => {
        const item = document.createElement("div");
        item.className = "ops-item";
        const ts = er.timestamp ? new Date(er.timestamp * 1000).toLocaleString() : "-";
        item.textContent = `[${er.category}] ${er.status} · ID: ${er.correlation_id || "-"} · ${ts} — ${er.summary || ""}`;
        list.appendChild(item);
      });
      eBox.appendChild(list);
    }

    // 8. Backup & Recovery
    const b = data.backup || {};
    const bBox = el("ops-backup");
    bBox.textContent = "";
    bBox.appendChild(
      kvList([
        ["Persisted Backup Status", b.available ? "AVAILABLE" : "UNAVAILABLE"],
        ["Last Backup Time", b.last_backup_at || "Not persisted"],
        ["Verification Status", b.verification_status || "UNAVAILABLE"],
        ["Last Restore Test", b.last_restore_test_at || "Not persisted"],
      ])
    );
    (b.warnings || []).forEach((bw) => {
      const wEl = document.createElement("div");
      wEl.className = "ops-warn";
      wEl.textContent = bw;
      bBox.appendChild(wEl);
    });
  }

  async function loadOpsSummary() {
    clearFeedback();
    try {
      const data = await apiFetch("/api/v1/ops/summary");
      state.summary = data;
      renderSummary(data);
    } catch (err) {
      showFeedback(err.message, "error");
    }
  }

  async function connectOps() {
    const raw = el("bearer-token").value.trim();
    if (!raw) {
      showFeedback("Paste a valid tenant-scoped Bearer JWT to connect.", "error");
      return;
    }
    state.token = raw;
    clearFeedback();
    try {
      const who = await apiFetch("/api/v1/runtime/whoami");
      el("identity-status").textContent = "Tenant: " + (who.tenant_id || "-") + " | Principal: " + (who.principal_id || "-");
      el("btn-disconnect").disabled = false;
      el("btn-refresh-ops").disabled = false;
      await loadOpsSummary();
    } catch (err) {
      resetToUnauthenticated("Not authenticated");
      showFeedback(err.message, "error");
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    el("btn-connect").addEventListener("click", connectOps);
    el("btn-refresh-ops").addEventListener("click", loadOpsSummary);
    el("btn-disconnect").addEventListener("click", () => {
      resetToUnauthenticated("Not authenticated");
    });
  });
})();
