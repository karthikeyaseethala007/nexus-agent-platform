(function () {
  "use strict";

  const state = {
    token: "",
    identity: null,
    agents: [],
    sessions: [],
    sessionsOffset: 0,
    sessionsHasMore: false,
    session: null,
    turns: [],
    toolsById: {},
    batches: [],
    inFlight: false,
    pendingRetry: null,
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

  function newIdempotencyKey() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return "msg-" + window.crypto.randomUUID();
    }
    return "msg-" + Date.now() + "-" + Math.random().toString(16).slice(2, 10);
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
    const errCode = data.detail && data.detail.error_code;
    const errMsg = (data.detail && data.detail.message) || data.message || "";
    const isSepDuties = errCode === "ERR_UNAUTHORIZED_APPROVER" || String(errMsg).includes("Separation of duties");
    if (resp.status === 401 && !isSepDuties) {
      resetToUnauthenticated("Session expired / Unauthorized (401)");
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

  function isSessionActive() {
    if (!state.session) return false;
    const st = String(state.session.lifecycle_state || "");
    return st === "RESERVED" || st === "ACTIVE";
  }

  function updateControlsState() {
    const authed = Boolean(state.token);
    const active = authed && isSessionActive();
    el("btn-new-session").disabled = !authed || !el("select-agent").value;
    el("btn-load-session").disabled = !authed;
    el("btn-refresh-sessions").disabled = !authed;
    el("btn-open-end").disabled = !active;
    el("btn-refresh-approvals").disabled = !authed || !state.session;
    el("composer-input").disabled = !active || state.inFlight;
    el("btn-send").disabled = !active || state.inFlight;

    if (!state.session) {
      el("session-status-text").textContent = "No active session. Start a new conversation or load an existing Session ID.";
    } else {
      const statusSuffix = isSessionActive() ? "" : " (read-only)";
      el("session-status-text").textContent =
        "Session: " +
        state.session.session_id +
        " | Agent: " +
        state.session.agent_id +
        " | State: " +
        state.session.lifecycle_state +
        statusSuffix;
    }
  }

  function renderAgentSelector() {
    const sel = el("select-agent");
    sel.textContent = "";
    const activeAgents = state.agents.filter((a) => !a.revoked && a.enabled !== false);
    if (activeAgents.length === 0) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "-- No enabled agents available --";
      sel.appendChild(opt);
      updateControlsState();
      return;
    }
    activeAgents.forEach((ag) => {
      const opt = document.createElement("option");
      opt.value = ag.agent_id;
      opt.textContent = (ag.name || ag.agent_id) + " (" + ag.model_id + ")";
      sel.appendChild(opt);
    });
    updateControlsState();
  }

  function renderMessages(forceScrollBottom) {
    const box = el("chat-messages");
    const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
    box.textContent = "";

    const ordered = state.turns.slice().sort((a, b) => (a.seq_no || 0) - (b.seq_no || 0));
    if (ordered.length === 0) {
      const empty = document.createElement("div");
      empty.className = "state-box";
      empty.textContent = state.session
        ? isSessionActive()
          ? "Session started. Send a message below."
          : "No messages in this ended conversation (read-only)."
        : "Select an authorized agent and start a conversation.";
      box.appendChild(empty);
      return;
    }

    ordered.forEach((t) => {
      const role = String(t.role || "assistant").toLowerCase();
      const bubble = document.createElement("div");
      bubble.className = "msg-bubble " + (role === "user" ? "msg-user" : role === "tool" ? "msg-tool" : "msg-assistant");

      const header = document.createElement("div");
      header.className = "msg-role";
      header.textContent = role + (t.seq_no ? " #" + t.seq_no : "");
      bubble.appendChild(header);

      const body = document.createElement("div");
      if (role === "tool" && t.tool_result) {
        const tr = t.tool_result;
        body.textContent =
          "Tool " +
          (tr.tool_name || t.content || "unknown") +
          " — status: " +
          (tr.status || "UNKNOWN") +
          (tr.reconciliation_required ? " (reconciliation required)" : "");
      } else {
        body.textContent = t.content || "";
      }
      bubble.appendChild(body);
      box.appendChild(bubble);
    });

    if (forceScrollBottom || nearBottom) {
      box.scrollTop = box.scrollHeight;
    }
  }

  function renderTools() {
    const list = el("tools-list");
    list.textContent = "";
    const entries = Object.values(state.toolsById);
    const batches = Array.isArray(state.batches) ? state.batches : [];
    if (entries.length === 0 && batches.length === 0) {
      const empty = document.createElement("div");
      empty.className = "state-box";
      empty.textContent = "No tool executions in this session yet.";
      list.appendChild(empty);
      return;
    }

    batches.forEach((batch) => {
      const card = document.createElement("div");
      card.className = "tool-card";

      const head = document.createElement("div");
      head.className = "tool-card-head";
      const titleSpan = document.createElement("span");
      titleSpan.textContent = "Batch (" + (batch.turn_key || "-") + " r" + String(batch.round_idx || 0) + ")";
      const stSpan = document.createElement("span");
      stSpan.className = "status-pill " + (
        batch.batch_status === "COMPLETED"
          ? "status-enabled"
          : batch.batch_status === "CONTINUABLE" || batch.batch_status === "WAITING_HUMAN_APPROVAL"
            ? "status-disabled"
            : "status-revoked"
      );
      stSpan.textContent = batch.batch_status || "UNKNOWN";
      head.appendChild(titleSpan);
      head.appendChild(stSpan);
      card.appendChild(head);

      (batch.intents || []).forEach((it) => {
        const line = document.createElement("div");
        line.textContent = "#" + String(it.index + 1) + " " + (it.tool_name || "tool") + ": " + (it.status || "PENDING");
        card.appendChild(line);
      });

      if (batch.batch_status === "UNKNOWN_RECONCILIATION_REQUIRED") {
        const unk = document.createElement("div");
        unk.textContent = "Execution outcome UNKNOWN; reconciliation required before retrying.";
        card.appendChild(unk);
      } else if (batch.batch_status === "WAITING_HUMAN_APPROVAL") {
        const wait = document.createElement("div");
        wait.textContent = "Further authorized human approval required before continuation.";
        card.appendChild(wait);
      } else if (batch.batch_status === "FAILED") {
        const fail = document.createElement("div");
        fail.textContent = "Batch failed deterministically; cannot auto-retry.";
        card.appendChild(fail);
      } else if (batch.can_continue === true) {
        const actions = document.createElement("div");
        actions.className = "tool-actions";
        const btnCont = document.createElement("button");
        btnCont.type = "button";
        btnCont.className = "btn btn-primary";
        btnCont.textContent = "Continue Batch";
        btnCont.disabled = state.inFlight;
        btnCont.addEventListener("click", () => handleContinueBatch(batch.turn_key, batch.round_idx, btnCont));
        actions.appendChild(btnCont);
        card.appendChild(actions);
      }

      list.appendChild(card);
    });

    entries.forEach((tool) => {
      const card = document.createElement("div");
      card.className = "tool-card";

      const head = document.createElement("div");
      head.className = "tool-card-head";
      const nameSpan = document.createElement("span");
      nameSpan.textContent = tool.tool_name || "tool";
      const stSpan = document.createElement("span");
      stSpan.className = "status-pill " + (
        tool.status === "COMMITTED" || tool.status === "APPROVED"
          ? "status-enabled"
          : tool.status === "PENDING_APPROVAL" || tool.status === "PENDING"
            ? "status-disabled"
            : "status-revoked"
      );
      stSpan.textContent = tool.status || "UNKNOWN";
      head.appendChild(nameSpan);
      head.appendChild(stSpan);
      card.appendChild(head);

      const idLine = document.createElement("div");
      idLine.textContent = "Execution ID: " + (tool.tool_execution_id || tool.tool_call_id || "-");
      card.appendChild(idLine);

      if (tool.requested_by) {
        const reqLine = document.createElement("div");
        reqLine.textContent = "Requested by: " + tool.requested_by;
        card.appendChild(reqLine);
      }

      if (tool.status === "PENDING_APPROVAL") {
        const note = document.createElement("div");
        note.textContent = "Human approval required (separation of duties enforced server-side).";
        card.appendChild(note);

        const actions = document.createElement("div");
        actions.className = "tool-actions";
        const execId = tool.tool_execution_id || tool.tool_call_id;

        const btnApp = document.createElement("button");
        btnApp.type = "button";
        btnApp.className = "btn btn-primary";
        btnApp.textContent = "Approve";
        btnApp.addEventListener("click", () => handleApprovalAction(execId, "approve", tool));

        const btnRej = document.createElement("button");
        btnRej.type = "button";
        btnRej.className = "btn btn-danger";
        btnRej.textContent = "Reject";
        btnRej.addEventListener("click", () => handleApprovalAction(execId, "reject", tool));

        actions.appendChild(btnApp);
        actions.appendChild(btnRej);
        card.appendChild(actions);
      } else if (tool.status === "PENDING" && tool.requires_human_approval === true) {
        const execId = tool.tool_execution_id || tool.tool_call_id;
        const note = document.createElement("div");
        note.textContent = "Approved. Ready for server-side execution of original stored arguments.";
        card.appendChild(note);

        const actions = document.createElement("div");
        actions.className = "tool-actions";
        const btnExec = document.createElement("button");
        btnExec.type = "button";
        btnExec.className = "btn btn-primary";
        btnExec.textContent = "Execute Approved Action";
        btnExec.disabled = state.inFlight;
        btnExec.addEventListener("click", () => handleExecuteApproved(execId, btnExec));
        actions.appendChild(btnExec);
        card.appendChild(actions);
      } else if (tool.status === "UNKNOWN" || tool.reconciliation_required) {
        const unk = document.createElement("div");
        unk.textContent = "Outcome UNKNOWN; reconciliation required before retrying.";
        card.appendChild(unk);
      } else if (tool.status === "COMMITTED") {
        if (tool.approved_by) {
          const appLine = document.createElement("div");
          appLine.textContent = "Approved by: " + tool.approved_by;
          card.appendChild(appLine);
        }
        if (tool.continuation_requested_by) {
          const execLine = document.createElement("div");
          execLine.textContent = "Executed by: " + tool.continuation_requested_by;
          card.appendChild(execLine);
        }
      } else if (tool.message && (tool.status === "FAILED" || tool.status === "ERROR" || tool.status === "DENIED" || tool.status === "REJECTED" || tool.status === "EXPIRED")) {
        const msg = document.createElement("div");
        msg.textContent = tool.message;
        card.appendChild(msg);
      }

      list.appendChild(card);
    });
  }

  async function handleExecuteApproved(execId, btnEl) {
    if (state.inFlight) return;
    state.inFlight = true;
    if (btnEl) btnEl.disabled = true;
    clearFeedback();
    try {
      const res = await apiFetch("/api/v1/tools/" + encodeURIComponent(execId) + "/execute", {
        method: "POST",
      });
      if (res.status === "COMMITTED") {
        showFeedback("Approved tool '" + execId + "' executed (COMMITTED).", "success");
      } else if (res.status === "UNKNOWN" || res.reconciliation_required) {
        showFeedback("Tool execution outcome is UNKNOWN; reconciliation required before retrying.", "error");
      } else {
        showFeedback("Tool execution finished with status: " + (res.status || "FAILED"), "error");
      }
      await refreshToolStatuses();
    } catch (err) {
      showFeedback(err.message, "error");
      await refreshToolStatuses();
    } finally {
      state.inFlight = false;
      updateControlsState();
    }
  }

  async function handleContinueBatch(turnKey, roundIdx, btnEl) {
    if (!state.session || state.inFlight) return;
    state.inFlight = true;
    if (btnEl) btnEl.disabled = true;
    clearFeedback();
    updateControlsState();
    const sid = state.session.session_id;
    try {
      const res = await apiFetch("/api/v1/text/sessions/" + encodeURIComponent(sid) + "/batches/continue", {
        method: "POST",
        body: JSON.stringify({ turn_key: turnKey, round_idx: Number(roundIdx || 0) }),
      });
      if (res.status === "COMPLETED") {
        showFeedback("Batch continuation completed.", "success");
      } else if (res.status === "WAITING_HUMAN_APPROVAL") {
        showFeedback("Batch requires human approval before continuing.", "error");
      } else if (res.status === "UNKNOWN_RECONCILIATION_REQUIRED") {
        showFeedback("Batch outcome is UNKNOWN; reconciliation required before retrying.", "error");
      } else {
        showFeedback("Batch continuation finished with status: " + (res.status || "FAILED"), "error");
      }
      await loadExistingSession();
      await loadSessionsPage(true);
    } catch (err) {
      showFeedback(err.message, "error");
      await loadExistingSession();
    } finally {
      state.inFlight = false;
      updateControlsState();
    }
  }

  async function handleApprovalAction(execId, action, tool) {
    clearFeedback();
    try {
      if (action === "approve") {
        const rawName = String(tool.tool_name || "");
        const expectedName = rawName.startsWith("n8n:") ? rawName.slice(4) : rawName;
        await apiFetch("/api/v1/tools/" + encodeURIComponent(execId) + "/approve", {
          method: "POST",
          body: JSON.stringify({ expected_tool_name: expectedName }),
        });
        showFeedback("Tool execution '" + execId + "' approved.", "success");
      } else {
        await apiFetch("/api/v1/tools/" + encodeURIComponent(execId) + "/reject", {
          method: "POST",
          body: JSON.stringify({ reason: "Rejected by reviewer in conversation UI" }),
        });
        showFeedback("Tool execution '" + execId + "' rejected.", "success");
      }
      await refreshToolStatuses();
    } catch (err) {
      showFeedback(err.message, "error");
    }
  }

  async function refreshToolStatuses() {
    const ids = Object.keys(state.toolsById);
    for (const id of ids) {
      try {
        const res = await apiFetch("/api/v1/tools/" + encodeURIComponent(id));
        if (res.execution) {
          state.toolsById[id] = Object.assign({}, state.toolsById[id], res.execution);
        }
      } catch (_) {
        // Ignore if not registered in model_tool_executions
      }
    }
    renderTools();
  }

  function renderSessionsList() {
    const box = el("sessions-list");
    box.textContent = "";
    if (!state.token) {
      const msg = document.createElement("div");
      msg.className = "state-box";
      msg.textContent = "Connect to load recent conversations.";
      box.appendChild(msg);
      el("btn-load-more-sessions").hidden = true;
      return;
    }
    if (state.sessions.length === 0) {
      const msg = document.createElement("div");
      msg.className = "state-box";
      msg.textContent = "No conversations found for this tenant.";
      box.appendChild(msg);
      el("btn-load-more-sessions").hidden = true;
      return;
    }
    state.sessions.forEach((s) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "session-item" + (state.session && state.session.session_id === s.session_id ? " active" : "");

      const top = document.createElement("div");
      top.className = "session-item-top";
      const agSpan = document.createElement("span");
      agSpan.textContent = s.agent_name || s.agent_id;
      const stSpan = document.createElement("span");
      const ended = s.lifecycle_state !== "RESERVED" && s.lifecycle_state !== "ACTIVE";
      stSpan.className = "status-pill " + (s.agent_revoked ? "status-revoked" : ended || !s.agent_enabled ? "status-disabled" : "status-enabled");
      stSpan.textContent = s.agent_revoked ? "REVOKED" : !s.agent_enabled ? "DISABLED" : s.lifecycle_state;
      top.appendChild(agSpan);
      top.appendChild(stSpan);
      btn.appendChild(top);

      const meta = document.createElement("div");
      meta.className = "session-item-meta";
      const ts = s.last_activity_at ? new Date(s.last_activity_at * 1000).toLocaleString() : "-";
      meta.textContent = s.session_id + " · " + (s.turn_count || 0) + " turns · " + ts;
      btn.appendChild(meta);

      btn.addEventListener("click", () => {
        el("input-session-id").value = s.session_id;
        loadExistingSession();
      });
      box.appendChild(btn);
    });
    el("btn-load-more-sessions").hidden = !state.sessionsHasMore;
  }

  async function loadSessionsPage(reset) {
    if (!state.token) return;
    if (reset) {
      state.sessions = [];
      state.sessionsOffset = 0;
    }
    try {
      const res = await apiFetch("/api/v1/text/sessions?limit=20&offset=" + state.sessionsOffset);
      const batch = Array.isArray(res.sessions) ? res.sessions : [];
      if (reset) {
        state.sessions = batch;
      } else {
        const seen = new Set(state.sessions.map((s) => s.session_id));
        state.sessions = state.sessions.concat(batch.filter((s) => !seen.has(s.session_id)));
      }
      state.sessionsOffset += batch.length;
      state.sessionsHasMore = Boolean(res.has_more);
      renderSessionsList();
    } catch (err) {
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

      const agResp = await apiFetch("/api/v1/agents");
      state.agents = Array.isArray(agResp.agents) ? agResp.agents : [];
      renderAgentSelector();
      await loadSessionsPage(true);
    } catch (err) {
      showFeedback(err.message, "error");
    }
  }

  async function startNewSession() {
    clearFeedback();
    el("retry-bar").hidden = true;
    state.pendingRetry = null;
    const agentId = el("select-agent").value;
    if (!agentId) return;
    try {
      const res = await apiFetch("/api/v1/text/sessions", {
        method: "POST",
        body: JSON.stringify({ agent_id: agentId }),
      });
      state.session = res.session;
      state.turns = [];
      state.toolsById = {};
      el("input-session-id").value = res.session.session_id;
      renderMessages(true);
      renderTools();
      updateControlsState();
      await loadSessionsPage(true);
      showFeedback("Started conversation " + res.session.session_id, "success");
    } catch (err) {
      showFeedback(err.message, "error");
    }
  }

  async function loadExistingSession() {
    clearFeedback();
    el("retry-bar").hidden = true;
    state.pendingRetry = null;
    const sid = el("input-session-id").value.trim();
    if (!sid) {
      showFeedback("Enter a Session ID to load.", "error");
      return;
    }
    try {
      const hist = await apiFetch("/api/v1/text/sessions/" + encodeURIComponent(sid) + "/history");
      state.session = hist.session;
      state.turns = Array.isArray(hist.turns) ? hist.turns : [];
      state.batches = Array.isArray(hist.batches) ? hist.batches : [];
      state.toolsById = {};
      state.turns.forEach((t) => {
        if (t.role === "tool" && t.tool_result) {
          const tid = t.tool_result.tool_execution_id || t.tool_result.tool_call_id || t.tool_execution_id;
          if (tid) state.toolsById[tid] = t.tool_result;
        }
      });
      await refreshToolStatuses();
      renderMessages(true);
      renderSessionsList();
      updateControlsState();
    } catch (err) {
      showFeedback(err.message, "error");
    }
  }

  async function sendTurn(messageText, idemKey) {
    if (!state.session || state.inFlight) return;
    clearFeedback();
    el("retry-bar").hidden = true;
    state.inFlight = true;
    el("composer-status").textContent = "Executing...";
    updateControlsState();

    const key = idemKey || newIdempotencyKey();
    const sid = state.session.session_id;

    try {
      const res = await apiFetch("/api/v1/text/sessions/" + encodeURIComponent(sid) + "/messages", {
        method: "POST",
        body: JSON.stringify({ message: messageText, idempotency_key: key }),
      });
      state.pendingRetry = null;
      el("composer-input").value = "";
      if (Array.isArray(res.tool_results)) {
        res.tool_results.forEach((tr) => {
          const tid = tr.tool_execution_id || tr.tool_call_id;
          if (tid) state.toolsById[tid] = tr;
        });
      }
      await loadExistingSession();
      await loadSessionsPage(true);
      if (res.status === "WAITING_HUMAN_APPROVAL") {
        showFeedback("Action requires human approval before execution.", "error");
      } else if (res.status === "UNKNOWN_RECONCILIATION_REQUIRED") {
        showFeedback("Tool outcome is UNKNOWN; reconciliation required before retrying.", "error");
      }
    } catch (err) {
      showFeedback(err.message, "error");
      // Never auto-retry or offer blind retry on ambiguous 504 timeouts
      if (err.status === 502 || err.status === 503) {
        state.pendingRetry = { message: messageText, idempotencyKey: key };
        el("retry-message").textContent = "Temporary failure (" + err.status + "). Retry safely with the same idempotency key?";
        el("retry-bar").hidden = false;
      } else {
        state.pendingRetry = null;
      }
    } finally {
      state.inFlight = false;
      el("composer-status").textContent = "";
      updateControlsState();
    }
  }

  async function endCurrentSession() {
    if (!state.session) return;
    clearFeedback();
    const sid = state.session.session_id;
    try {
      const res = await apiFetch("/api/v1/text/sessions/" + encodeURIComponent(sid) + "/end", {
        method: "POST",
        body: JSON.stringify({ reason: "USER_ENDED" }),
      });
      state.session = res.session;
      el("end-confirm-box").hidden = true;
      updateControlsState();
      await loadSessionsPage(true);
      showFeedback("Session '" + sid + "' ended.", "success");
    } catch (err) {
      showFeedback(err.message, "error");
    }
  }

  function resetToUnauthenticated(statusText) {
    state.token = "";
    state.identity = null;
    state.agents = [];
    state.session = null;
    state.sessions = [];
    state.sessionsOffset = 0;
    state.sessionsHasMore = false;
    state.turns = [];
    state.toolsById = {};
    state.pendingRetry = null;
    el("bearer-token").value = "";
    el("identity-status").textContent = statusText || "Not authenticated";
    el("btn-disconnect").disabled = true;
    renderAgentSelector();
    renderSessionsList();
    renderMessages(true);
    renderTools();
    updateControlsState();
  }

  document.addEventListener("DOMContentLoaded", () => {
    el("btn-connect").addEventListener("click", connectSession);
    el("btn-disconnect").addEventListener("click", () => {
      resetToUnauthenticated("Not authenticated");
    });

    el("btn-new-session").addEventListener("click", startNewSession);
    el("btn-load-session").addEventListener("click", loadExistingSession);
    el("btn-refresh-sessions").addEventListener("click", () => loadSessionsPage(true));
    el("btn-load-more-sessions").addEventListener("click", () => loadSessionsPage(false));
    el("btn-refresh-approvals").addEventListener("click", refreshToolStatuses);
    el("btn-open-end").addEventListener("click", () => {
      el("end-confirm-box").hidden = false;
    });
    el("btn-cancel-end").addEventListener("click", () => {
      el("end-confirm-box").hidden = true;
    });
    el("btn-confirm-end").addEventListener("click", endCurrentSession);

    el("composer-form").addEventListener("submit", (e) => {
      e.preventDefault();
      const txt = el("composer-input").value.trim();
      if (txt) sendTurn(txt, null);
    });

    el("composer-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        const txt = el("composer-input").value.trim();
        if (txt) sendTurn(txt, null);
      }
    });

    el("btn-retry-turn").addEventListener("click", () => {
      if (state.pendingRetry) {
        sendTurn(state.pendingRetry.message, state.pendingRetry.idempotencyKey);
      }
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !el("end-confirm-box").hidden) {
        el("end-confirm-box").hidden = true;
      }
    });
  });
})();
