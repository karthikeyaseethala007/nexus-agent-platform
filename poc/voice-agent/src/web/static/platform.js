(function () {
  "use strict";

  const state = {
    token: "",
    tenantId: "",
    activeSection: "overview",
    inFlight: new Set(),
    pendingChatIdemKey: null,
    pendingPlanIdemKey: null,
  };

  const TITLES = {
    overview: "Dashboard & Platform Overview",
    agents: "Agent Library & Agent Builder",
    workspace: "Chat & Multi-Agent Workspace",
    workflows: "Workflow Automation & n8n Integration",
    voice: "Voice-Agent Management & Call Monitoring",
    media: "AI Video & Audio Creation Workspace",
    assets: "Media Asset Library & Generation History",
    mcp: "MCP & External Integrations",
    approvals: "Approvals & Execution History",
    usage: "Usage, Costs & Monitoring",
    access: "Tenant, User & Access Management",
  };

  const $ = (id) => document.getElementById(id);

  function showAlert(msg) {
    const el = $("global-alert");
    if (!msg) {
      el.hidden = true;
      el.textContent = "";
      return;
    }
    el.textContent = msg;
    el.hidden = false;
  }

  function clearSessionState(preserveAlert = false) {
    state.token = "";
    state.tenantId = "";
    state.pendingChatIdemKey = null;
    state.pendingPlanIdemKey = null;
    $("principal-badge").textContent = "Disconnected";
    $("principal-badge").className = "pill-status muted";
    $("btn-auth-clear").disabled = true;
    $("kpi-health").textContent = "Connect JWT";
    $("kpi-agents").textContent = "—";
    $("kpi-approvals").textContent = "—";
    $("kpi-strict").textContent = "—";
    $("overview-json").textContent = "Connect with a valid Bearer JWT to load /api/v1/ops/summary.";
    $("lib-list").textContent = "No library definitions loaded.";
    $("registered-agents-list").textContent = "—";
    $("chat-session-id").value = "";
    if ($("plan-id-input")) $("plan-id-input").value = "";
    if ($("plan-status-summary")) {
      $("plan-status-summary").className = "notice-info";
      $("plan-status-summary").textContent = "No execution plan loaded.";
    }
    if ($("plan-output")) $("plan-output").textContent = "No execution plan loaded.";
    if ($("btn-chat-execute-plan")) $("btn-chat-execute-plan").disabled = false;
    if ($("btn-chat-approve-plan")) $("btn-chat-approve-plan").disabled = false;
    if ($("btn-chat-reject-plan")) $("btn-chat-reject-plan").disabled = false;
    if ($("mem-health-summary")) {
      $("mem-health-summary").className = "notice-info";
      $("mem-health-summary").textContent = "Mem0 backend: Connect JWT to inspect health.";
    }
    if ($("mem-output")) $("mem-output").textContent = "Connect JWT to inspect Mem0 workspace.";
    if ($("ext-channels-summary")) {
      $("ext-channels-summary").className = "notice-info";
      $("ext-channels-summary").textContent = "Agent-Reach channels: Connect JWT to inspect installation & health.";
    }
    if ($("ext-channels-output")) $("ext-channels-output").textContent = "Connect JWT to inspect /api/v1/external/channels.";
    if ($("chat-sessions-select")) {
      $("chat-sessions-select").textContent = "";
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "-- New Session --";
      $("chat-sessions-select").appendChild(opt);
    }
    $("chat-output").textContent = "No turn executed yet.";
    $("delegate-output").textContent = "No delegation executed yet.";
    $("n8n-output").textContent = "Connect JWT to inspect /api/v1/n8n/status.";
    $("voice-output").textContent = "Connect JWT to inspect /api/v1/voice/sessions and /api/v1/calls.";
    $("media-caps-box").textContent = "Connect JWT to probe /api/v1/media/capabilities.";
    if ($("media-jobs-list")) $("media-jobs-list").textContent = "Connect JWT to manage media jobs.";
    $("assets-output").textContent = "Connect JWT to inspect /api/v1/media/jobs and /api/v1/media/assets.";
    $("mcp-output").textContent = "Connect JWT to inspect /api/v1/mcp/servers.";
    $("approvals-list").textContent = "Connect JWT to inspect /api/v1/approvals.";
    $("usage-output").textContent = "Connect JWT to inspect /api/v1/usage.";
    $("access-output").textContent = "Connect JWT to inspect /api/v1/runtime/whoami and /api/v1/models.";
    if (!preserveAlert) showAlert("");
  }

  async function withSubmitGuard(opKey, formOrBtn, fn) {
    if (state.inFlight.has(opKey)) return;
    state.inFlight.add(opKey);
    const btn = formOrBtn && formOrBtn.tagName === "FORM"
      ? formOrBtn.querySelector('button[type="submit"]')
      : formOrBtn;
    if (btn) btn.disabled = true;
    try {
      await fn();
    } finally {
      state.inFlight.delete(opKey);
      if (btn) btn.disabled = false;
    }
  }

  async function api(path, opts = {}) {
    if (!state.token) {
      throw new Error("Connect a tenant-scoped Bearer JWT first.");
    }
    const headers = Object.assign(
      { Authorization: `Bearer ${state.token}` },
      opts.body ? { "Content-Type": "application/json" } : {},
      opts.headers || {}
    );
    const resp = await fetch(path, {
      method: opts.method || "GET",
      headers,
      body: opts.body ? JSON.stringify(opts.body) : undefined,
    });
    const data = await resp.json().catch(() => ({}));
    if (resp.status === 401) {
      clearSessionState(true);
      throw new Error("Session expired or unauthorized (401). Reconnect a valid Bearer JWT.");
    }
    if (!resp.ok) {
      const detail = data.detail || {};
      throw new Error(detail.message || detail.error_code || `HTTP ${resp.status}`);
    }
    return data;
  }

  function switchSection(name) {
    state.activeSection = name;
    $("section-title").textContent = TITLES[name] || "Nexus Platform";
    document.querySelectorAll(".side-link").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.section === name);
    });
    document.querySelectorAll(".content-area > section").forEach((sec) => {
      const match = sec.id === `sec-${name}`;
      sec.hidden = !match;
      sec.classList.toggle("active", match);
    });
    $("sidebar").classList.remove("open");
    if (state.token) {
      loadSection(name).catch((err) => showAlert(err.message));
    }
  }

  function resetAgentForm() {
    $("ag-edit-mode").value = "create";
    $("ag-expected-version").value = "";
    $("ag-id").value = "";
    $("ag-id").disabled = false;
    $("ag-name").value = "";
    $("ag-model").value = "openrouter/gpt-4o-mini";
    $("ag-cred-mode").value = "CENTRAL";
    $("ag-prompt").value = "";
  }

  async function loadOverview() {
    const data = await api("/api/v1/ops/summary");
    $("kpi-health").textContent = data.health ? data.health.control_plane : "unknown";
    $("kpi-agents").textContent = data.agents && data.agents.total != null ? String(data.agents.total) : "—";
    $("kpi-approvals").textContent = data.executions && data.executions.pending_approval != null ? String(data.executions.pending_approval) : "—";
    $("kpi-strict").textContent = data.health ? String(Boolean(data.health.strict_mode)) : "—";
    $("overview-json").textContent = JSON.stringify(data, null, 2);
  }

  async function loadAgentsAndLibrary() {
    const q = encodeURIComponent($("lib-search").value.trim());
    const [libData, regData] = await Promise.all([
      api(`/api/v1/agents/library?query=${q}`),
      api("/api/v1/agents"),
    ]);

    const libBox = $("lib-list");
    libBox.textContent = "";
    if (!libData.agents || libData.agents.length === 0) {
      libBox.textContent = "No specialist definitions in library.";
    } else {
      libData.agents.forEach((ag) => {
        const row = document.createElement("div");
        row.className = "list-item";
        const info = document.createElement("div");
        info.textContent = `${ag.name} (${ag.agent_id}) — ${ag.category} [${ag.risk_level}]`;
        const btn = document.createElement("button");
        btn.className = "btn btn-secondary btn-sm";
        btn.type = "button";
        btn.textContent = ag.enabled ? "Enabled" : "Activate";
        btn.disabled = Boolean(ag.enabled);
        btn.addEventListener("click", () => withSubmitGuard(`act:${ag.agent_id}`, btn, async () => {
          try {
            let firstModel = "openrouter/gpt-4o-mini";
            try {
              const models = await api("/api/v1/models");
              if (models.models && models.models[0] && models.models[0].model_id) {
                firstModel = models.models[0].model_id;
              }
            } catch (_e) { /* fallback if model:read not granted */ }
            await api(`/api/v1/agents/library/${encodeURIComponent(ag.agent_id)}/activate`, {
              method: "POST",
              body: { model_id: firstModel, credential_mode: "CENTRAL" },
            });
            await loadAgentsAndLibrary();
          } catch (err) {
            showAlert(err.message);
          }
        }));
        row.appendChild(info);
        row.appendChild(btn);
        libBox.appendChild(row);
      });
    }

    const regBox = $("registered-agents-list");
    regBox.textContent = "";
    if (!regData.agents || regData.agents.length === 0) {
      regBox.textContent = "No active tenant agents registered.";
    } else {
      regData.agents.forEach((ag) => {
        const row = document.createElement("div");
        row.className = "list-item";
        const label = document.createElement("span");
        const st = ag.revoked ? "REVOKED" : ag.enabled ? "ENABLED" : "DISABLED";
        label.textContent = `${ag.agent_id} (${ag.model_id}) — ${st} [v${ag.version || 1}]`;
        const actions = document.createElement("div");
        actions.className = "row-actions";
        if (!ag.revoked) {
          const editBtn = document.createElement("button");
          editBtn.className = "btn btn-secondary btn-sm";
          editBtn.type = "button";
          editBtn.textContent = "Edit";
          editBtn.addEventListener("click", () => {
            $("ag-edit-mode").value = "edit";
            $("ag-expected-version").value = ag.version != null ? String(ag.version) : "";
            $("ag-id").value = ag.agent_id || "";
            $("ag-id").disabled = true;
            $("ag-name").value = ag.name || "";
            $("ag-model").value = ag.model_id || "openrouter/gpt-4o-mini";
            $("ag-cred-mode").value = ag.credential_mode || "CENTRAL";
            $("ag-prompt").value = ag.system_prompt || "";
          });
          const toggleBtn = document.createElement("button");
          toggleBtn.className = "btn btn-secondary btn-sm";
          toggleBtn.type = "button";
          toggleBtn.textContent = ag.enabled ? "Disable" : "Enable";
          toggleBtn.addEventListener("click", () => withSubmitGuard(`tog:${ag.agent_id}`, toggleBtn, async () => {
            try {
              const ep = ag.enabled ? "disable" : "enable";
              await api(`/api/v1/agents/${encodeURIComponent(ag.agent_id)}/${ep}`, {
                method: "POST",
                body: { expected_version: ag.version != null ? Number(ag.version) : undefined },
              });
              await loadAgentsAndLibrary();
            } catch (err) {
              showAlert(err.message);
            }
          }));
          const revokeBtn = document.createElement("button");
          revokeBtn.className = "btn btn-secondary btn-sm";
          revokeBtn.type = "button";
          revokeBtn.textContent = "Revoke";
          revokeBtn.addEventListener("click", () => withSubmitGuard(`rev:${ag.agent_id}`, revokeBtn, async () => {
            try {
              await api(`/api/v1/agents/${encodeURIComponent(ag.agent_id)}/revoke`, {
                method: "POST",
                body: { reason: "Revoked from Platform UI", expected_version: ag.version != null ? Number(ag.version) : undefined },
              });
              await loadAgentsAndLibrary();
            } catch (err) {
              showAlert(err.message);
            }
          }));
          actions.appendChild(editBtn);
          actions.appendChild(toggleBtn);
          actions.appendChild(revokeBtn);
        }
        row.appendChild(label);
        row.appendChild(actions);
        regBox.appendChild(row);
      });
    }
  }

  async function loadTextSessions() {
    const sel = $("chat-sessions-select");
    if (!sel) return;
    const data = await api("/api/v1/text/sessions");
    sel.textContent = "";
    const defOpt = document.createElement("option");
    defOpt.value = "";
    defOpt.textContent = "-- New Session --";
    sel.appendChild(defOpt);
    (data.sessions || []).forEach((s) => {
      const opt = document.createElement("option");
      opt.value = s.session_id;
      opt.textContent = `${s.session_id} (${s.agent_id} — ${s.lifecycle_state})`;
      sel.appendChild(opt);
    });
  }

  async function loadMediaCapabilities() {
    const [data, provData, workerData, projData] = await Promise.all([
      api("/api/v1/media/capabilities"),
      api("/api/v1/media/providers").catch(() => ({ providers: [] })),
      api("/api/v1/media/worker/status").catch(() => ({ available: false, reason: "Unavailable" })),
      api("/api/v1/media/projects").catch(() => ({ projects: [] })),
    ]);
    if ($("media-worker-badge")) {
      $("media-worker-badge").textContent = workerData.available
        ? `Worker ${workerData.worker_id}: AVAILABLE (active=${workerData.active_jobs}/${workerData.concurrency_limit})`
        : `Worker: UNAVAILABLE — ${workerData.reason || "No isolated worker attached"}`;
    }
    const box = $("media-caps-box");
    box.textContent = "";
    Object.entries(data.capabilities || {}).forEach(([k, v]) => {
      const row = document.createElement("div");
      row.className = "list-item";
      row.textContent = `${k}: ${v.available ? "AVAILABLE" : "UNAVAILABLE"} — ${v.reason}`;
      box.appendChild(row);
    });
    (provData.providers || []).forEach((p) => {
      const row = document.createElement("div");
      row.className = "list-item";
      row.textContent = `Provider ${p.provider_id} (${p.kind}): creds=${Boolean(p.credentials_configured)}, reachable=${Boolean(p.provider_reachable)}, live_tested=${Boolean(p.live_tested)}, rate=${p.rate_limit_per_minute}/m, cost=$${p.estimated_unit_cost_usd}`;
      box.appendChild(row);
    });
    const projBox = $("media-projects-list");
    if (projBox) {
      projBox.textContent = "";
      if (!projData.projects || projData.projects.length === 0) {
        projBox.textContent = "No media projects created.";
      } else {
        projData.projects.forEach((p) => {
          const row = document.createElement("div");
          row.className = "list-item";
          row.textContent = `${p.project_id} — ${p.title} (${p.scene_count} scenes, ${p.status})`;
          projBox.appendChild(row);
        });
      }
    }
  }

  async function loadApprovals() {
    const filterEl = $("approvals-filter");
    const statusParam = filterEl ? filterEl.value : "PENDING_APPROVAL";
    const qs = statusParam ? `?status=${encodeURIComponent(statusParam)}` : "?status=";
    const data = await api(`/api/v1/approvals${qs}`);
    const box = $("approvals-list");
    box.textContent = "";
    const items = data.approvals || data.pending || [];
    if (items.length === 0) {
      box.textContent = statusParam ? `No executions in status ${statusParam}.` : "No executions found.";
      return;
    }
    items.forEach((item) => {
      const row = document.createElement("div");
      row.className = "list-item";
      const label = document.createElement("span");
      label.textContent = `${item.tool_execution_id} — ${item.tool_name} (${item.status})`;
      row.appendChild(label);

      if (item.status === "PENDING_APPROVAL") {
        const actions = document.createElement("div");
        actions.className = "row-actions";
        const appBtn = document.createElement("button");
        appBtn.className = "btn btn-primary btn-sm";
        appBtn.type = "button";
        appBtn.textContent = "Approve";
        appBtn.addEventListener("click", () => withSubmitGuard(`app:${item.tool_execution_id}`, appBtn, async () => {
          try {
            await api(`/api/v1/tools/${encodeURIComponent(item.tool_execution_id)}/approve`, { method: "POST", body: {} });
            await loadApprovals();
          } catch (err) {
            showAlert(err.message);
          }
        }));
        const rejBtn = document.createElement("button");
        rejBtn.className = "btn btn-secondary btn-sm";
        rejBtn.type = "button";
        rejBtn.textContent = "Reject";
        rejBtn.addEventListener("click", () => withSubmitGuard(`rej:${item.tool_execution_id}`, rejBtn, async () => {
          try {
            await api(`/api/v1/tools/${encodeURIComponent(item.tool_execution_id)}/reject`, { method: "POST", body: { reason: "Rejected from UI" } });
            await loadApprovals();
          } catch (err) {
            showAlert(err.message);
          }
        }));
        actions.appendChild(appBtn);
        actions.appendChild(rejBtn);
        row.appendChild(actions);
      } else if (item.status === "UNKNOWN") {
        const note = document.createElement("span");
        note.className = "pill-status muted";
        note.textContent = "Reconciliation required (no auto-redispatch)";
        row.appendChild(note);
      }
      box.appendChild(row);
    });
  }

  async function loadSection(name) {
    showAlert("");
    if (name === "overview") return loadOverview();
    if (name === "agents") return loadAgentsAndLibrary();
    if (name === "workspace") return loadTextSessions().catch(() => {});
    if (name === "workflows") {
      $("n8n-output").textContent = JSON.stringify(await api("/api/v1/n8n/status"), null, 2);
      return;
    }
    if (name === "voice") {
      const [sessions, calls, workers] = await Promise.all([
        api("/api/v1/voice/sessions"),
        api("/api/v1/calls"),
        api("/api/v1/runtime/workers"),
      ]);
      $("voice-output").textContent = JSON.stringify({ sessions, calls, workers }, null, 2);
      return;
    }
    if (name === "media") return loadMediaCapabilities();
    if (name === "assets") {
      const q = $("assets-search") ? encodeURIComponent($("assets-search").value.trim()) : "";
      const [jobs, assets] = await Promise.all([api("/api/v1/media/jobs"), api(`/api/v1/media/assets?query=${q}`)]);
      const jobsBox = $("media-jobs-list");
      if (jobsBox) {
        jobsBox.textContent = "";
        if (!jobs.jobs || jobs.jobs.length === 0) {
          jobsBox.textContent = "No media jobs queued.";
        } else {
          jobs.jobs.forEach((j) => {
            const row = document.createElement("div");
            row.className = "list-item";
            const label = document.createElement("span");
            const extra = j.output_asset_id ? ` -> asset:${j.output_asset_id}` : (j.error ? ` — ${j.error}` : "");
            const retryTag = j.retry_eligible ? " [retryable]" : "";
            label.textContent = `${j.job_id} — ${j.title} [${j.capability}] (${j.status})${retryTag}${extra}`;
            row.appendChild(label);
            const actions = document.createElement("div");
            actions.className = "row-actions";
            if (j.status === "AWAITING_APPROVAL") {
              const appBtn = document.createElement("button");
              appBtn.className = "btn btn-primary btn-sm";
              appBtn.type = "button";
              appBtn.textContent = "Approve";
              appBtn.addEventListener("click", () => withSubmitGuard(`mapp:${j.job_id}`, appBtn, async () => {
                try {
                  await api(`/api/v1/media/jobs/${encodeURIComponent(j.job_id)}/approve`, { method: "POST" });
                  await loadSection("assets");
                } catch (err) { showAlert(err.message); }
              }));
              actions.appendChild(appBtn);
            }
            if (j.status === "APPROVED" || j.status === "PENDING") {
              const exBtn = document.createElement("button");
              exBtn.className = "btn btn-secondary btn-sm";
              exBtn.type = "button";
              exBtn.textContent = "Run Worker";
              exBtn.addEventListener("click", () => withSubmitGuard(`mex:${j.job_id}`, exBtn, async () => {
                try {
                  await api(`/api/v1/media/jobs/${encodeURIComponent(j.job_id)}/execute`, { method: "POST" });
                  await loadSection("assets");
                } catch (err) { showAlert(err.message); }
              }));
              actions.appendChild(exBtn);
            }
            if (j.status !== "COMPLETED" && j.status !== "UNKNOWN" && j.status !== "CANCELLED") {
              const cBtn = document.createElement("button");
              cBtn.className = "btn btn-secondary btn-sm";
              cBtn.type = "button";
              cBtn.textContent = "Cancel";
              cBtn.addEventListener("click", () => withSubmitGuard(`mcan:${j.job_id}`, cBtn, async () => {
                try {
                  await api(`/api/v1/media/jobs/${encodeURIComponent(j.job_id)}/cancel`, { method: "POST" });
                  await loadSection("assets");
                } catch (err) { showAlert(err.message); }
              }));
              actions.appendChild(cBtn);
            }
            row.appendChild(actions);
            jobsBox.appendChild(row);
          });
        }
      }
      $("assets-output").textContent = JSON.stringify({ jobs: jobs.jobs, assets: assets.assets }, null, 2);
      return;
    }
    if (name === "mcp") {
      $("mcp-output").textContent = JSON.stringify(await api("/api/v1/mcp/servers"), null, 2);
      return;
    }
    if (name === "approvals") return loadApprovals();
    if (name === "usage") {
      $("usage-output").textContent = JSON.stringify(await api("/api/v1/usage"), null, 2);
      return;
    }
    if (name === "access") {
      const [whoami, models] = await Promise.all([api("/api/v1/runtime/whoami"), api("/api/v1/models")]);
      $("access-output").textContent = JSON.stringify({ whoami, models }, null, 2);
    }
  }

  // Event wiring
  $("side-nav").addEventListener("click", (e) => {
    const btn = e.target.closest(".side-link");
    if (btn && btn.dataset.section) switchSection(btn.dataset.section);
  });

  $("btn-menu").addEventListener("click", () => $("sidebar").classList.toggle("open"));

  $("btn-auth-connect").addEventListener("click", async () => {
    const tok = $("jwt-input").value.trim();
    if (!tok) return showAlert("Enter a Bearer JWT.");
    clearSessionState(false);
    state.token = tok;
    try {
      const who = await api("/api/v1/runtime/whoami");
      state.tenantId = who.tenant_id || "";
      $("principal-badge").textContent = `${who.principal_id} (${state.tenantId})`;
      $("principal-badge").className = "pill-status ok";
      $("btn-auth-clear").disabled = false;
      await loadSection(state.activeSection);
    } catch (err) {
      clearSessionState(true);
      showAlert(err.message);
    }
  });

  $("btn-auth-clear").addEventListener("click", () => clearSessionState(false));

  $("form-lib-import").addEventListener("submit", (e) => {
    e.preventDefault();
    withSubmitGuard("lib-import", e.target, async () => {
      try {
        const tools = $("imp-tools").value.split(",").map((s) => s.trim()).filter(Boolean);
        await api("/api/v1/agents/library/import", {
          method: "POST",
          body: {
            allowed_tools: tools,
            definitions: [{
              id: $("imp-id").value.trim(),
              name: $("imp-name").value.trim(),
              category: $("imp-cat").value.trim(),
              system_prompt: $("imp-prompt").value.trim(),
              tools,
            }],
          },
        });
        await loadAgentsAndLibrary();
      } catch (err) {
        showAlert(err.message);
      }
    });
  });

  if ($("form-agent-save")) {
    $("form-agent-save").addEventListener("submit", (e) => {
      e.preventDefault();
      withSubmitGuard("agent-save", e.target, async () => {
        try {
          const mode = $("ag-edit-mode").value;
          const aid = $("ag-id").value.trim();
          const expVer = $("ag-expected-version").value.trim();
          if (mode === "edit") {
            await api(`/api/v1/agents/${encodeURIComponent(aid)}`, {
              method: "PATCH",
              body: {
                name: $("ag-name").value.trim(),
                model_id: $("ag-model").value.trim(),
                credential_mode: $("ag-cred-mode").value,
                system_prompt: $("ag-prompt").value.trim(),
                expected_version: expVer ? Number(expVer) : undefined,
              },
            });
          } else {
            await api("/api/v1/agents", {
              method: "POST",
              body: {
                agent_id: aid,
                name: $("ag-name").value.trim(),
                model_id: $("ag-model").value.trim(),
                credential_mode: $("ag-cred-mode").value,
                system_prompt: $("ag-prompt").value.trim(),
                enabled: true,
                create_only: true,
              },
            });
          }
          resetAgentForm();
          await loadAgentsAndLibrary();
        } catch (err) {
          // Preserve form inputs on optimistic concurrency conflict or validation failure
          showAlert(err.message);
        }
      });
    });
  }

  if ($("btn-ag-reset")) {
    $("btn-ag-reset").addEventListener("click", resetAgentForm);
  }

  if ($("chat-sessions-select")) {
    $("chat-sessions-select").addEventListener("change", (e) => {
      $("chat-session-id").value = e.target.value;
    });
  }

  if ($("btn-chat-sessions-refresh")) {
    $("btn-chat-sessions-refresh").addEventListener("click", () => loadTextSessions().catch((e) => showAlert(e.message)));
  }

  if ($("btn-chat-history")) {
    $("btn-chat-history").addEventListener("click", async () => {
      try {
        const sid = $("chat-session-id").value.trim();
        if (!sid) return showAlert("Select or enter a Session ID first.");
        const hist = await api(`/api/v1/text/sessions/${encodeURIComponent(sid)}/history`);
        $("chat-output").textContent = JSON.stringify(hist, null, 2);
      } catch (err) {
        showAlert(err.message);
      }
    });
  }

  if ($("btn-chat-end")) {
    $("btn-chat-end").addEventListener("click", () => withSubmitGuard("chat-end", $("btn-chat-end"), async () => {
      try {
        const sid = $("chat-session-id").value.trim();
        if (!sid) return showAlert("Select or enter a Session ID to end.");
        const res = await api(`/api/v1/text/sessions/${encodeURIComponent(sid)}/end`, {
          method: "POST",
          body: { reason: "USER_ENDED_FROM_UI" },
        });
        $("chat-output").textContent = JSON.stringify(res, null, 2);
        await loadTextSessions().catch(() => {});
      } catch (err) {
        showAlert(err.message);
      }
    }));
  }

  $("form-chat-send").addEventListener("submit", (e) => {
    e.preventDefault();
    withSubmitGuard("chat-send", e.target, async () => {
      try {
        let sid = $("chat-session-id").value.trim();
        if (!sid) {
          const created = await api("/api/v1/text/sessions", {
            method: "POST",
            body: { agent_id: $("chat-agent-id").value.trim() },
          });
          sid = created.session.session_id;
          $("chat-session-id").value = sid;
        }
        if (!state.pendingChatIdemKey) {
          state.pendingChatIdemKey = `ui-turn-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        }
        const res = await api(`/api/v1/text/sessions/${encodeURIComponent(sid)}/messages`, {
          method: "POST",
          body: {
            message: $("chat-message").value,
            idempotency_key: state.pendingChatIdemKey,
          },
        });
        state.pendingChatIdemKey = null;
    state.pendingPlanIdemKey = null;
        $("chat-output").textContent = JSON.stringify(res, null, 2);
      } catch (err) {
        showAlert(err.message);
      }
    });
  });

  async function ensureWorkspaceSessionId() {
    let sid = $("chat-session-id").value.trim();
    if (!sid) {
      const created = await api("/api/v1/text/sessions", {
        method: "POST",
        body: { agent_id: $("chat-agent-id").value.trim() },
      });
      sid = created.session.session_id;
      $("chat-session-id").value = sid;
    }
    return sid;
  }

  function renderPlanResult(res) {
    const plan = res && res.plan ? res.plan : null;
    const summaryEl = $("plan-status-summary");
    const execBtn = $("btn-chat-execute-plan");
    const approveBtn = $("btn-chat-approve-plan");
    const rejectBtn = $("btn-chat-reject-plan");
    if (summaryEl) {
      if (!plan) {
        summaryEl.className = "notice-info";
        summaryEl.textContent = res && res.reason ? `Lightweight chat (${res.reason})` : "No execution plan loaded.";
      } else {
        const stepsSummary = (plan.steps || []).map((s) => `${s.step_id}:${s.status}`).join(" | ");
        const costInfo = `est=$${Number(plan.estimated_cost_usd || 0).toFixed(4)} actual=$${Number(plan.actual_cost_usd || 0).toFixed(4)} tokens=${Number(plan.total_tokens || 0)}`;
        const warn = ["FAILED", "UNKNOWN", "CANCELLED"].includes(plan.status);
        const reconHint = plan.status === "UNKNOWN" ? " | Reconciliation required: ordinary retry disabled" : "";
        summaryEl.className = warn ? "notice-warn" : "notice-info";
        summaryEl.textContent = `Agent: ${plan.agent_id} | Status: ${plan.status} | Approval: ${plan.requires_approval ? (plan.approved ? "APPROVED" : "REQUIRED") : "NOT_REQUIRED"} | ${costInfo}${stepsSummary ? ` | Steps: ${stepsSummary}` : ""}${reconHint}${plan.error ? ` | Error: ${plan.error}` : ""}`;
      }
    }
    const terminalOrAmbiguous = Boolean(plan && ["UNKNOWN", "CANCELLED", "COMPLETED"].includes(plan.status));
    if (execBtn) execBtn.disabled = terminalOrAmbiguous;
    if (approveBtn) approveBtn.disabled = terminalOrAmbiguous;
    if (rejectBtn) rejectBtn.disabled = terminalOrAmbiguous;
    $("plan-output").textContent = JSON.stringify(res, null, 2);
  }

  $("btn-chat-create-plan").addEventListener("click", (e) => {
    withSubmitGuard("chat-create-plan", e.target, async () => {
      try {
        const sid = await ensureWorkspaceSessionId();
        if (!state.pendingPlanIdemKey) {
          state.pendingPlanIdemKey = `ui-plan-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        }
        const res = await api(`/api/v1/text/sessions/${encodeURIComponent(sid)}/plan`, {
          method: "POST",
          body: {
            agent_id: $("chat-agent-id").value.trim(),
            message: $("chat-message").value.trim(),
            idempotency_key: state.pendingPlanIdemKey,
          },
        });
        state.pendingPlanIdemKey = null;
        if (res.plan && res.plan.plan_id) {
          $("plan-id-input").value = res.plan.plan_id;
        }
        renderPlanResult(res);
      } catch (err) {
        showAlert(err.message);
      }
    });
  });

  $("btn-chat-inspect-plan").addEventListener("click", (e) => {
    withSubmitGuard("chat-inspect-plan", e.target, async () => {
      try {
        const sid = $("chat-session-id").value.trim();
        const pid = $("plan-id-input").value.trim();
        if (!sid) return showAlert("Enter or load a Session ID first.");
        const url = pid
          ? `/api/v1/text/sessions/${encodeURIComponent(sid)}/plans/${encodeURIComponent(pid)}`
          : `/api/v1/text/sessions/${encodeURIComponent(sid)}/plans`;
        const res = await api(url);
        if (res.plan && res.plan.plan_id) $("plan-id-input").value = res.plan.plan_id;
        renderPlanResult(res);
      } catch (err) {
        showAlert(err.message);
      }
    });
  });

  $("btn-chat-approve-plan").addEventListener("click", (e) => {
    withSubmitGuard("chat-approve-plan", e.target, async () => {
      try {
        const sid = $("chat-session-id").value.trim();
        const pid = $("plan-id-input").value.trim();
        if (!sid || !pid) return showAlert("Session ID and Plan ID are required.");
        const res = await api(`/api/v1/text/sessions/${encodeURIComponent(sid)}/plans/${encodeURIComponent(pid)}/approve`, {
          method: "POST",
          body: { decision: "approve", reason: "Approved in /platform workspace" },
        });
        renderPlanResult(res);
      } catch (err) {
        showAlert(err.message);
      }
    });
  });

  $("btn-chat-reject-plan").addEventListener("click", (e) => {
    withSubmitGuard("chat-reject-plan", e.target, async () => {
      try {
        const sid = $("chat-session-id").value.trim();
        const pid = $("plan-id-input").value.trim();
        if (!sid || !pid) return showAlert("Session ID and Plan ID are required.");
        const res = await api(`/api/v1/text/sessions/${encodeURIComponent(sid)}/plans/${encodeURIComponent(pid)}/approve`, {
          method: "POST",
          body: { decision: "reject", reason: "Rejected in /platform workspace" },
        });
        renderPlanResult(res);
      } catch (err) {
        showAlert(err.message);
      }
    });
  });

  $("btn-chat-execute-plan").addEventListener("click", (e) => {
    withSubmitGuard("chat-execute-plan", e.target, async () => {
      try {
        const sid = $("chat-session-id").value.trim();
        const pid = $("plan-id-input").value.trim();
        if (!sid || !pid) return showAlert("Session ID and Plan ID are required.");
        const res = await api(`/api/v1/text/sessions/${encodeURIComponent(sid)}/plans/${encodeURIComponent(pid)}/execute`, {
          method: "POST",
          body: {},
        });
        renderPlanResult(res);
      } catch (err) {
        showAlert(err.message);
      }
    });
  });

  if ($("btn-mem-refresh")) {
    $("btn-mem-refresh").addEventListener("click", (e) => {
      withSubmitGuard("mem-refresh", e.target, async () => {
        try {
          const scope = $("mem-scope").value;
          const q = $("mem-query").value.trim();
          const aid = $("chat-agent-id").value.trim();
          const sid = $("chat-session-id").value.trim();
          const params = new URLSearchParams({ scope });
          if (q) params.set("query", q);
          if (aid) params.set("agent_id", aid);
          if (sid) params.set("session_id", sid);
          const res = await api(`/api/v1/memory?${params.toString()}`);
          if ($("mem-health-summary") && res.health) {
            const h = res.health;
            $("mem-health-summary").className = h.status === "healthy" ? "notice-info" : "notice-warn";
            $("mem-health-summary").textContent = `Mem0 status: ${h.status} | Active backend: ${h.provider} | mem0ai installed: ${Boolean(h.mem0_installed)}`;
          }
          $("mem-output").textContent = JSON.stringify(res, null, 2);
        } catch (err) { showAlert(err.message); }
      });
    });
  }

  if ($("btn-mem-add")) {
    $("btn-mem-add").addEventListener("click", (e) => {
      withSubmitGuard("mem-add", e.target, async () => {
        try {
          const res = await api("/api/v1/memory", {
            method: "POST",
            body: {
              scope: $("mem-scope").value,
              content: $("mem-content").value.trim(),
              agent_id: $("chat-agent-id").value.trim() || null,
              session_id: $("chat-session-id").value.trim() || null,
            },
          });
          if (res.memory_id) $("mem-id-input").value = res.memory_id;
          $("mem-output").textContent = JSON.stringify(res, null, 2);
        } catch (err) { showAlert(err.message); }
      });
    });
  }

  if ($("btn-mem-update")) {
    $("btn-mem-update").addEventListener("click", (e) => {
      withSubmitGuard("mem-update", e.target, async () => {
        try {
          const mid = $("mem-id-input").value.trim();
          if (!mid) return showAlert("Memory ID is required.");
          const res = await api(`/api/v1/memory/${encodeURIComponent(mid)}`, {
            method: "PUT",
            body: {
              scope: $("mem-scope").value,
              content: $("mem-content").value.trim(),
              agent_id: $("chat-agent-id").value.trim() || null,
              session_id: $("chat-session-id").value.trim() || null,
            },
          });
          $("mem-output").textContent = JSON.stringify(res, null, 2);
        } catch (err) { showAlert(err.message); }
      });
    });
  }

  if ($("btn-mem-delete")) {
    $("btn-mem-delete").addEventListener("click", (e) => {
      withSubmitGuard("mem-delete", e.target, async () => {
        try {
          const mid = $("mem-id-input").value.trim();
          if (!mid) return showAlert("Memory ID is required.");
          const params = new URLSearchParams({ scope: $("mem-scope").value });
          if ($("chat-agent-id").value.trim()) params.set("agent_id", $("chat-agent-id").value.trim());
          if ($("chat-session-id").value.trim()) params.set("session_id", $("chat-session-id").value.trim());
          const res = await api(`/api/v1/memory/${encodeURIComponent(mid)}?${params.toString()}`, { method: "DELETE" });
          $("mem-output").textContent = JSON.stringify(res, null, 2);
        } catch (err) { showAlert(err.message); }
      });
    });
  }

  if ($("btn-ext-channels-refresh")) {
    $("btn-ext-channels-refresh").addEventListener("click", (e) => {
      withSubmitGuard("ext-refresh", e.target, async () => {
        try {
          const res = await api("/api/v1/external/channels");
          if ($("ext-channels-summary") && res.summary) {
            const s = res.summary;
            $("ext-channels-summary").className = s.ready_count > 0 ? "notice-info" : "notice-warn";
            $("ext-channels-summary").textContent = `Channels: ${s.total} | Installed: ${s.installed_count} | Ready: ${s.ready_count} | Missing deps: ${s.missing_dependency_count} | Auth required: ${s.auth_required_count}`;
          }
          $("ext-channels-output").textContent = JSON.stringify(res, null, 2);
        } catch (err) { showAlert(err.message); }
      });
    });
  }

  async function toggleExtChannel(enabled, btn) {
    withSubmitGuard("ext-toggle", btn, async () => {
      try {
        const cid = $("ext-channel-id").value.trim();
        if (!cid) return showAlert("Channel ID is required.");
        const res = await api(`/api/v1/external/channels/${encodeURIComponent(cid)}/toggle`, {
          method: "POST",
          body: { enabled },
        });
        $("ext-channels-output").textContent = JSON.stringify(res, null, 2);
      } catch (err) { showAlert(err.message); }
    });
  }
  if ($("btn-ext-channel-enable")) $("btn-ext-channel-enable").addEventListener("click", (e) => toggleExtChannel(true, e.target));
  if ($("btn-ext-channel-disable")) $("btn-ext-channel-disable").addEventListener("click", (e) => toggleExtChannel(false, e.target));

  $("form-delegate").addEventListener("submit", (e) => {
    e.preventDefault();
    withSubmitGuard("delegate", e.target, async () => {
      try {
        const parentId = $("del-parent").value.trim();
        const res = await api(`/api/v1/agents/${encodeURIComponent(parentId)}/delegate`, {
          method: "POST",
          body: {
            specialist_agent_id: $("del-spec").value.trim(),
            task_prompt: $("del-prompt").value.trim(),
            idempotency_key: `ui-del-${Date.now()}`,
            approved: $("del-approved").checked,
          },
        });
        $("delegate-output").textContent = JSON.stringify(res, null, 2);
      } catch (err) {
        showAlert(err.message);
      }
    });
  });

  $("form-media-job").addEventListener("submit", (e) => {
    e.preventDefault();
    withSubmitGuard("media-job", e.target, async () => {
      try {
        const res = await api("/api/v1/media/jobs", {
          method: "POST",
          body: {
            capability: $("media-cap").value,
            title: $("media-title").value.trim(),
            prompt_or_script: $("media-script").value.trim(),
            approved: $("media-approved").checked,
          },
        });
        showAlert(`Media job queued: ${res.job.job_id} (${res.job.status})`);
      } catch (err) {
        showAlert(err.message);
      }
    });
  });

  if ($("form-media-project")) {
    $("form-media-project").addEventListener("submit", (e) => {
      e.preventDefault();
      withSubmitGuard("media-proj", e.target, async () => {
        try {
          const assets = $("mproj-assets").value.split(",").map((s) => s.trim()).filter(Boolean);
          const created = await api("/api/v1/media/projects", {
            method: "POST",
            body: {
              title: $("mproj-title").value.trim(),
              script_text: $("mproj-script").value.trim(),
              scene_assets: assets,
            },
          });
          const renderRes = await api(`/api/v1/media/projects/${encodeURIComponent(created.project.project_id)}/render`, {
            method: "POST",
            body: { approved: false },
          });
          $("mproj-output").textContent = JSON.stringify({ project: created.project, render_job: renderRes.job }, null, 2);
        } catch (err) {
          showAlert(err.message);
        }
      });
    });
  }

  $("btn-refresh-overview").addEventListener("click", () => loadSection("overview").catch((e) => showAlert(e.message)));
  $("btn-lib-search").addEventListener("click", () => loadSection("agents").catch((e) => showAlert(e.message)));
  $("btn-agents-refresh").addEventListener("click", () => loadSection("agents").catch((e) => showAlert(e.message)));
  $("btn-n8n-refresh").addEventListener("click", () => loadSection("workflows").catch((e) => showAlert(e.message)));
  $("btn-media-probe").addEventListener("click", () => loadSection("media").catch((e) => showAlert(e.message)));
  $("btn-assets-refresh").addEventListener("click", () => loadSection("assets").catch((e) => showAlert(e.message)));
  $("btn-mcp-refresh").addEventListener("click", () => loadSection("mcp").catch((e) => showAlert(e.message)));
  $("btn-approvals-refresh").addEventListener("click", () => loadSection("approvals").catch((e) => showAlert(e.message)));
  if ($("approvals-filter")) {
    $("approvals-filter").addEventListener("change", () => loadSection("approvals").catch((e) => showAlert(e.message)));
  }
  if ($("btn-load-workspace")) {
    $("btn-load-workspace").addEventListener("click", async () => {
      try {
        const parentId = $("del-parent").value.trim();
        if (!parentId) return showAlert("Enter a Parent Agent ID to inspect its workspace.");
        const snap = await api(`/api/v1/agents/${encodeURIComponent(parentId)}/workspace`);
        $("delegate-output").textContent = JSON.stringify(snap, null, 2);
      } catch (err) {
        showAlert(err.message);
      }
    });
  }
  $("btn-usage-refresh").addEventListener("click", () => loadSection("usage").catch((e) => showAlert(e.message)));
  $("btn-access-refresh").addEventListener("click", () => loadSection("access").catch((e) => showAlert(e.message)));
})();
