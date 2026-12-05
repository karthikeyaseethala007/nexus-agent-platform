(function () {
  "use strict";

  const state = {
    token: "",
    identity: null,
    models: [],
    agents: [],
    selectedAgent: null,
    busy: false,
  };

  const el = (id) => document.getElementById(id);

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

  function setView(viewName) {
    el("view-list").hidden = viewName !== "list";
    el("view-form").hidden = viewName !== "create" && viewName !== "edit";
    el("view-detail").hidden = viewName !== "detail";

    el("nav-list").classList.toggle("active", viewName === "list");
    el("nav-create").classList.toggle("active", viewName === "create" || viewName === "edit");
    el("nav-detail").hidden = !state.selectedAgent && viewName !== "detail";
    el("nav-detail").classList.toggle("active", viewName === "detail");
  }

  async function apiFetch(path, options) {
    if (!state.token) {
      throw new Error("Please enter a valid Bearer JWT and click Connect.");
    }
    const opts = Object.assign({ method: "GET" }, options || {});
    const headers = Object.assign(
      { Authorization: "Bearer " + state.token },
      opts.body ? { "Content-Type": "application/json" } : {},
      opts.headers || {}
    );
    const resp = await fetch(path, Object.assign({}, opts, { headers }));
    let data = {};
    try {
      data = await resp.json();
    } catch (_) {
      data = {};
    }
    if (resp.status === 401) {
      state.token = "";
      state.identity = null;
      el("bearer-token").value = "";
      el("identity-status").textContent = "Session expired / Unauthorized (401)";
      el("btn-disconnect").disabled = true;
      throw new Error((data.detail && data.detail.message) || "Authentication expired or invalid (401).");
    }
    if (!resp.ok) {
      const msg = (data.detail && data.detail.message) || data.message || ("HTTP " + resp.status);
      const err = new Error(msg);
      err.status = resp.status;
      err.errorCode = data.detail && data.detail.error_code;
      throw err;
    }
    return data;
  }

  function agentLifecycleLabel(ag) {
    if (ag.revoked) return "REVOKED";
    return ag.enabled === false ? "DISABLED" : "ENABLED";
  }

  function renderModelOptions(selectedModelId) {
    const select = el("field-model-id");
    select.textContent = "";
    const seen = new Set();
    const list = Array.isArray(state.models) ? state.models : [];

    if (list.length === 0 && !selectedModelId) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "-- No authorized tenant models configured --";
      select.appendChild(opt);
      return;
    }

    list.forEach((m) => {
      if (!m || !m.model_id || m.enabled === false || seen.has(m.model_id)) return;
      seen.add(m.model_id);
      const opt = document.createElement("option");
      opt.value = m.model_id;
      opt.textContent = m.model_id + " (" + (m.credential_mode || "CENTRAL") + ")";
      select.appendChild(opt);
    });

    if (selectedModelId && !seen.has(selectedModelId)) {
      const opt = document.createElement("option");
      opt.value = selectedModelId;
      opt.textContent = selectedModelId + " (current)";
      select.appendChild(opt);
    }

    if (selectedModelId) {
      select.value = selectedModelId;
    }
  }

  function renderAgentList() {
    const grid = el("agent-list-grid");
    const stateBox = el("list-state");
    grid.textContent = "";

    if (!state.token) {
      stateBox.textContent = "Connect with a valid Bearer JWT to load tenant agents.";
      stateBox.hidden = false;
      return;
    }

    if (state.agents.length === 0) {
      stateBox.textContent = "No agents configured for this tenant yet.";
      stateBox.hidden = false;
      return;
    }

    stateBox.hidden = true;
    state.agents.forEach((ag) => {
      const card = document.createElement("article");
      card.className = "agent-card";

      const top = document.createElement("div");
      top.className = "agent-card-top";

      const title = document.createElement("div");
      title.className = "agent-title";
      title.textContent = ag.name || ag.agent_id;

      const label = agentLifecycleLabel(ag);
      const pill = document.createElement("span");
      pill.className = "status-pill status-" + label.toLowerCase();
      pill.textContent = label;

      top.appendChild(title);
      top.appendChild(pill);
      card.appendChild(top);

      if (ag.description) {
        const desc = document.createElement("p");
        desc.className = "agent-desc";
        desc.textContent = ag.description;
        card.appendChild(desc);
      }

      const meta = document.createElement("div");
      meta.className = "agent-meta";
      const pairs = [
        ["ID", ag.agent_id],
        ["Model", ag.model_id],
        ["Credential", ag.credential_mode],
        ["Version", "v" + (ag.version || 1)],
      ];
      pairs.forEach(([k, v]) => {
        const item = document.createElement("span");
        item.textContent = k + ": " + (v || "-");
        meta.appendChild(item);
      });
      card.appendChild(meta);

      const openBtn = document.createElement("button");
      openBtn.type = "button";
      openBtn.className = "btn btn-secondary";
      openBtn.textContent = "Inspect & Manage";
      openBtn.addEventListener("click", () => openAgentDetail(ag.agent_id));
      card.appendChild(openBtn);

      grid.appendChild(card);
    });
  }

  async function refreshList() {
    el("list-state").textContent = "Loading agents...";
    el("list-state").hidden = false;
    try {
      const data = await apiFetch("/api/v1/agents");
      state.agents = Array.isArray(data.agents) ? data.agents : [];
      renderAgentList();
    } catch (err) {
      el("list-state").textContent = "Failed to load agents: " + err.message;
      showFeedback(err.message, "error");
    }
  }

  async function connectSession() {
    clearFeedback();
    const tok = el("bearer-token").value.trim();
    if (!tok) {
      showFeedback("Bearer JWT is required.", "error");
      return;
    }
    state.token = tok;
    try {
      const who = await apiFetch("/api/v1/runtime/whoami");
      state.identity = who;
      el("identity-status").textContent = "Tenant: " + who.tenant_id + " | Principal: " + who.principal_id;
      el("btn-disconnect").disabled = false;

      const modelsResp = await apiFetch("/api/v1/models");
      state.models = Array.isArray(modelsResp.models) ? modelsResp.models : [];
      renderModelOptions("");
      await refreshList();
      setView("list");
    } catch (err) {
      showFeedback(err.message, "error");
      renderAgentList();
    }
  }

  function openCreateForm() {
    clearFeedback();
    el("conflict-box").hidden = true;
    el("form-title").textContent = "Create Text Agent";
    el("form-mode").value = "create";
    el("form-expected-version").value = "";
    el("field-agent-id").disabled = false;
    el("field-agent-id").value = "";
    el("field-name").value = "";
    el("field-description").value = "";
    el("field-system-prompt").value = "You are a helpful Nexus AI assistant.";
    el("field-credential-mode").value = "CENTRAL";
    el("field-enabled-tools").value = "";
    el("field-mcp-servers").value = "";
    el("field-n8n-workflows").value = "";
    el("field-n8n-webhook-url").value = "";
    el("field-n8n-policies").value = "";
    el("row-allow-disabled").hidden = true;
    el("field-allow-disabled").checked = false;
    renderModelOptions("");
    setView("create");
  }

  function openEditForm(ag) {
    clearFeedback();
    el("conflict-box").hidden = true;
    const vc = ag.voice_config || {};
    el("form-title").textContent = "Edit Agent: " + ag.agent_id + " (v" + (ag.version || 1) + ")";
    el("form-mode").value = "edit";
    el("form-expected-version").value = String(ag.version || 1);
    el("field-agent-id").value = ag.agent_id;
    el("field-agent-id").disabled = true;
    el("field-name").value = ag.name || "";
    el("field-description").value = ag.description || vc.description || "";
    el("field-system-prompt").value = ag.system_prompt || "";
    el("field-credential-mode").value = ag.credential_mode || "CENTRAL";
    el("field-enabled-tools").value = Array.isArray(vc.enabled_tools) ? vc.enabled_tools.join(", ") : "";
    el("field-mcp-servers").value = Array.isArray(vc.mcp_servers) ? vc.mcp_servers.join(", ") : "";
    el("field-n8n-workflows").value = Array.isArray(vc.n8n_workflows) ? vc.n8n_workflows.join(", ") : "";
    el("field-n8n-webhook-url").value = vc.n8n_webhook_url || "";
    el("field-n8n-policies").value = vc.n8n_workflow_policies ? JSON.stringify(vc.n8n_workflow_policies, null, 2) : "";
    el("row-allow-disabled").hidden = ag.enabled !== false;
    el("field-allow-disabled").checked = ag.enabled === false;
    renderModelOptions(ag.model_id);
    setView("edit");
  }

  function parseCsv(raw) {
    return raw
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
  }

  async function submitAgentForm(evt) {
    evt.preventDefault();
    clearFeedback();
    el("conflict-box").hidden = true;

    const mode = el("form-mode").value;
    const agentId = el("field-agent-id").value.trim();
    const name = el("field-name").value.trim();
    const modelId = el("field-model-id").value.trim();
    if (!agentId || !name || !modelId) {
      showFeedback("Agent ID, Name, and Authorized Model are required.", "error");
      return;
    }

    const vc = {};
    const tools = parseCsv(el("field-enabled-tools").value);
    const servers = parseCsv(el("field-mcp-servers").value);
    const workflows = parseCsv(el("field-n8n-workflows").value);
    const webhookUrl = el("field-n8n-webhook-url").value.trim();
    const policiesRaw = el("field-n8n-policies").value.trim();

    if (tools.length) vc.enabled_tools = tools;
    if (servers.length) vc.mcp_servers = servers;
    if (workflows.length) vc.n8n_workflows = workflows;
    if (webhookUrl) vc.n8n_webhook_url = webhookUrl;
    if (policiesRaw) {
      try {
        vc.n8n_workflow_policies = JSON.parse(policiesRaw);
      } catch (_) {
        showFeedback("n8n Approval Policies must be valid JSON.", "error");
        return;
      }
    }

    el("btn-save-agent").disabled = true;
    try {
      let resp;
      if (mode === "create") {
        resp = await apiFetch("/api/v1/agents", {
          method: "POST",
          body: JSON.stringify({
            agent_id: agentId,
            name: name,
            description: el("field-description").value.trim() || null,
            system_prompt: el("field-system-prompt").value,
            model_id: modelId,
            credential_mode: el("field-credential-mode").value,
            voice_config: vc,
            create_only: true,
          }),
        });
        showFeedback("Agent '" + agentId + "' created.", "success");
      } else {
        const expectedVersion = Number(el("form-expected-version").value);
        resp = await apiFetch("/api/v1/agents/" + encodeURIComponent(agentId), {
          method: "PUT",
          body: JSON.stringify({
            name: name,
            description: el("field-description").value.trim(),
            system_prompt: el("field-system-prompt").value,
            model_id: modelId,
            credential_mode: el("field-credential-mode").value,
            voice_config: vc,
            expected_version: expectedVersion,
            allow_disabled_update: el("field-allow-disabled").checked,
          }),
        });
        showFeedback("Agent '" + agentId + "' updated to v" + resp.agent.version + ".", "success");
      }
      await refreshList();
      await openAgentDetail(resp.agent.agent_id);
    } catch (err) {
      if (err.status === 409 && mode === "edit") {
        el("conflict-message").textContent = err.message;
        el("conflict-box").hidden = false;
      }
      showFeedback(err.message, "error");
    } finally {
      el("btn-save-agent").disabled = false;
    }
  }

  function renderDetail(ag, statusRec, auditEvents) {
    state.selectedAgent = ag;
    const label = agentLifecycleLabel(ag);
    el("detail-name").textContent = (ag.name || ag.agent_id) + " [" + label + "]";
    el("detail-subtitle").textContent = ag.description || "Agent ID: " + ag.agent_id;

    const summary = el("detail-summary");
    summary.textContent = "";
    const vc = ag.voice_config || {};
    const policies = vc.n8n_workflow_policies ? Object.keys(vc.n8n_workflow_policies).join(", ") : "none";
    const items = [
      ["Agent ID", ag.agent_id],
      ["Status", label],
      ["Version", "v" + (ag.version || 1)],
      ["Model", ag.model_id],
      ["Credential Mode", ag.credential_mode],
      ["MCP Tools", Array.isArray(vc.enabled_tools) && vc.enabled_tools.length ? vc.enabled_tools.join(", ") : "none"],
      ["n8n Workflows", Array.isArray(vc.n8n_workflows) && vc.n8n_workflows.length ? vc.n8n_workflows.join(", ") : "none"],
      ["Approval Policies", policies],
    ];
    items.forEach(([k, v]) => {
      const box = document.createElement("div");
      box.className = "detail-kv";
      const ke = document.createElement("div");
      ke.className = "k";
      ke.textContent = k;
      const ve = document.createElement("div");
      ve.className = "v";
      ve.textContent = String(v);
      box.appendChild(ke);
      box.appendChild(ve);
      summary.appendChild(box);
    });

    const isRevoked = Boolean(ag.revoked);
    el("btn-edit-agent").disabled = isRevoked;
    el("btn-enable").disabled = isRevoked || ag.enabled !== false;
    el("btn-disable").disabled = isRevoked || ag.enabled === false;
    el("btn-open-revoke").disabled = isRevoked;
    el("revoke-confirm-box").hidden = true;

    el("detail-status-box").textContent = JSON.stringify(statusRec || {}, null, 2);

    const auditBox = el("detail-audit-list");
    auditBox.textContent = "";
    const events = Array.isArray(auditEvents) ? auditEvents : [];
    if (events.length === 0) {
      const empty = document.createElement("div");
      empty.className = "state-box";
      empty.textContent = "No audit events recorded.";
      auditBox.appendChild(empty);
    } else {
      events.forEach((evt) => {
        const row = document.createElement("div");
        row.className = "audit-item";
        row.textContent =
          (evt.operation || "EVENT") +
          " v" +
          (evt.version || "-") +
          " by " +
          (evt.actor_id || "unknown") +
          " — " +
          JSON.stringify(evt.details || {});
        auditBox.appendChild(row);
      });
    }
    setView("detail");
  }

  async function openAgentDetail(agentId) {
    clearFeedback();
    try {
      const [agResp, stResp, audResp] = await Promise.all([
        apiFetch("/api/v1/agents/" + encodeURIComponent(agentId)),
        apiFetch("/api/v1/agents/" + encodeURIComponent(agentId) + "/status"),
        apiFetch("/api/v1/agents/" + encodeURIComponent(agentId) + "/audit"),
      ]);
      renderDetail(agResp.agent, stResp.status, audResp.events);
    } catch (err) {
      showFeedback(err.message, "error");
    }
  }

  async function runLifecycleAction(action) {
    if (!state.selectedAgent || state.busy) return;
    state.busy = true;
    clearFeedback();
    const id = state.selectedAgent.agent_id;
    const expectedVersion = state.selectedAgent.version;
    try {
      if (action === "revoke") {
        const typed = el("revoke-confirm-input").value.trim();
        if (typed !== id) {
          showFeedback("Confirmation failed: typed Agent ID does not match '" + id + "'.", "error");
          return;
        }
        await apiFetch("/api/v1/agents/" + encodeURIComponent(id) + "/revoke", {
          method: "POST",
          body: JSON.stringify({
            expected_version: expectedVersion,
            reason: el("revoke-reason-input").value.trim() || "Revoked by tenant administrator",
          }),
        });
        showFeedback("Agent '" + id + "' revoked.", "success");
      } else {
        await apiFetch("/api/v1/agents/" + encodeURIComponent(id) + "/" + action, {
          method: "POST",
          body: JSON.stringify({ expected_version: expectedVersion }),
        });
        showFeedback("Agent '" + id + "' " + action + "d.", "success");
      }
      await refreshList();
      await openAgentDetail(id);
    } catch (err) {
      showFeedback(err.message, "error");
    } finally {
      state.busy = false;
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    el("btn-connect").addEventListener("click", connectSession);
    el("btn-disconnect").addEventListener("click", () => {
      state.token = "";
      state.identity = null;
      state.agents = [];
      state.selectedAgent = null;
      el("bearer-token").value = "";
      el("identity-status").textContent = "Not authenticated";
      el("btn-disconnect").disabled = true;
      renderAgentList();
      setView("list");
    });

    el("nav-list").addEventListener("click", () => setView("list"));
    el("nav-create").addEventListener("click", openCreateForm);
    el("nav-detail").addEventListener("click", () => {
      if (state.selectedAgent) setView("detail");
    });

    el("btn-refresh-list").addEventListener("click", refreshList);
    el("btn-go-create").addEventListener("click", openCreateForm);
    el("btn-cancel-form").addEventListener("click", () => setView("list"));
    el("btn-back-list").addEventListener("click", () => setView("list"));
    el("agent-form").addEventListener("submit", submitAgentForm);

    el("btn-reload-conflict").addEventListener("click", async () => {
      const id = el("field-agent-id").value.trim();
      if (!id) return;
      try {
        const latest = await apiFetch("/api/v1/agents/" + encodeURIComponent(id));
        openEditForm(latest.agent);
      } catch (err) {
        showFeedback(err.message, "error");
      }
    });

    el("btn-edit-agent").addEventListener("click", () => {
      if (state.selectedAgent) openEditForm(state.selectedAgent);
    });
    el("btn-refresh-detail").addEventListener("click", () => {
      if (state.selectedAgent) openAgentDetail(state.selectedAgent.agent_id);
    });
    el("btn-enable").addEventListener("click", () => runLifecycleAction("enable"));
    el("btn-disable").addEventListener("click", () => runLifecycleAction("disable"));
    el("btn-open-revoke").addEventListener("click", () => {
      if (!state.selectedAgent) return;
      el("revoke-expected-id").textContent = state.selectedAgent.agent_id;
      el("revoke-confirm-input").value = "";
      el("revoke-confirm-box").hidden = false;
      el("revoke-confirm-input").focus();
    });
    el("btn-cancel-revoke").addEventListener("click", () => {
      el("revoke-confirm-box").hidden = true;
    });
    el("btn-confirm-revoke").addEventListener("click", () => runLifecycleAction("revoke"));

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !el("revoke-confirm-box").hidden) {
        el("revoke-confirm-box").hidden = true;
      }
    });
  });
})();
