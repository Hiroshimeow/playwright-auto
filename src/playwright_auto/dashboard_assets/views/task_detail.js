import {endpointIdentity, taskPlacement} from "./topology.js?v=20260914-goal2-ops-v1";

function el(tag, value, className) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (value !== undefined && value !== null) node.textContent = value;
  return node;
}

function button(action, label, task, {disabled = false, emphasized = false, reason = null, requiresConfirmation = false} = {}) {
  const node = el("button", label);
  node.type = "button";
  node.dataset.control = action;
  node.dataset.taskId = task.task_id;
  node.dataset.version = String(task.version || 0);
  node.dataset.renderDisabled = String(Boolean(disabled));
  node.disabled = Boolean(disabled);
  if (reason) {
    node.title = String(reason);
    if (disabled || !requiresConfirmation) {
      node.dataset.disabledReason = String(reason);
    }
    if (requiresConfirmation) {
      node.dataset.confirmReason = String(reason);
    }
  }
  if (requiresConfirmation) {
    node.dataset.requiresConfirmation = "true";
  }
  if (emphasized) node.classList.add("control-emphasis");
  return node;
}

function changeGoalButton(task) {
  const node = el("button", "Change goal");
  node.type = "button";
  node.dataset.changeGoal = task.task_id;
  node.dataset.version = String(task.version || 0);
  return node;
}

function independentButton(action, label, task, {disabled = false, emphasized = false} = {}) {
  const node = el("button", label);
  node.type = "button";
  node.dataset.independentAction = action;
  node.dataset.taskId = task.task_id;
  node.dataset.version = String(task.version || 0);
  node.dataset.renderDisabled = String(Boolean(disabled));
  node.disabled = Boolean(disabled);
  if (emphasized) node.classList.add("control-emphasis");
  return node;
}

function selectedInput(detail, selectedRole) {
  const role = selectedRole || detail.active_role || null;
  return (role && detail.role_inputs?.[role]) || detail.active_input || null;
}

export function taskGoalBlocks(detail = {}) {
  const task = detail.task_text || detail.task_title || detail.task_id || "";
  const goal = detail.effective_goal || detail.task_text || detail.task_id || "";
  if (task === goal) {
    return [{key: "task-goal", label: "Task / Effective goal", text: task}];
  }
  return [
    {key: "task", label: "Task", text: task},
    {key: "effective-goal", label: "Effective goal", text: goal},
  ];
}

function reportSort(a, b) {
  const turn = Number(b.turn || 0) - Number(a.turn || 0);
  return turn || b._order - a._order;
}

function roleInput(detail, role) {
  if (detail.active_role === role) {
    const active = detail.active_hop || detail.active_input;
    if (detail.active_hop_id != null && active?.hop_id !== detail.active_hop_id) {
      return {hop_id: detail.active_hop_id};
    }
    if (active) return active;
  }
  return detail.role_inputs?.[role] || null;
}

function missingReportReason(detail, role, input = roleInput(detail, role)) {
  const expected = input?.expected_report;
  if (expected) {
    return `Expected ${expected}; no validated ${role} report has been recorded yet.`;
  }
  if (detail.active_role === role && detail.active_hop_id != null) {
    return `Current ${role} hop has not produced a validated report yet.`;
  }
  return `No validated ${role} report has been recorded yet.`;
}

export function reportMatchesHop(report, hop) {
  return hop?.hop_id != null && Boolean(hop.physical_role)
    && report?.hop_id === hop.hop_id && report.physical_role === hop.physical_role
    && report.material_type !== "handoff" && report.source_kind !== "route_json";
}

function reportForInput(reports, input) {
  if (input?.hop_id != null) return reports.find(report => reportMatchesHop(report, input)) || null;
  if (!input?.expected_report) return reports[0] || null;
  const turn = Number(input.turn);
  if (!Number.isFinite(turn) || turn <= 0) return null;
  return reports.find(report => Number(report.turn) === turn) || null;
}

function reportSelectionKey(report) {
  return report?.url || report?.material_url || null;
}

export function workflowReportModel(detail = {}, selectedRole = null, selectedReportUrl = null) {
  const roles = detail.roles || [];
  const physicalRoles = new Map(roles.map(role => [role.physical_role, role.logical_role]));
  const logicalRoles = new Set(roles.map(role => role.logical_role));
  const reports = (detail.reports || []).map((report, _order) => ({
    ...report,
    _order,
    _logicalRole: report.role || physicalRoles.get(report.physical_role) || null,
  })).filter(report => report._logicalRole && logicalRoles.has(report._logicalRole));

  const roleModels = roles.filter(role =>
    Number(role.turn || 0) > 0 || roleInput(detail, role.logical_role)?.hop_id != null
      || reports.some(report => report._logicalRole === role.logical_role)
  ).map(role => {
    const roleReports = reports.filter(report => report._logicalRole === role.logical_role).sort(reportSort);
    const input = roleInput(detail, role.logical_role);
    const current = reportForInput(roleReports, input);
    const expectedMissing = Boolean(input?.expected_report || input?.hop_id != null) && current === null;
    return {
      role: role.logical_role,
      physicalRole: role.physical_role,
      latest: roleReports[0] || null,
      current,
      reports: roleReports,
      expectedMissing,
      missingReason: current ? null : missingReportReason(detail, role.logical_role, input),
    };
  });
  const currentOrders = new Set(roleModels.filter(item => item.current).map(item => item.current._order));
  const olderReports = reports.filter(report => !currentOrders.has(report._order)).sort(reportSort);
  const newest = [...reports].sort(reportSort)[0] || null;
  const explicit = selectedReportUrl
    ? reports.find(report => reportSelectionKey(report) === selectedReportUrl)
    : null;
  const selectedRoleModel = roleModels.find(item => item.role === selectedRole)
    || roleModels.find(item => item.role === detail.active_role)
    || null;
  const closingModel = roleModels.find(item => item.role === (detail.closing_role || "PLAN")) || null;
  const selectedExpectedMissing = Boolean(
    !explicit && detail.status !== "DONE" && selectedRoleModel?.expectedMissing
  );
  const selectedReport = explicit || (detail.status === "DONE"
    ? closingModel?.current || closingModel?.latest || newest
    : selectedExpectedMissing
      ? null
      : selectedRoleModel?.current || newest);
  const coverage = `${roleModels.filter(item => item.current).length}/${roleModels.length}`;
  const missingRole = selectedRoleModel || roleModels[0] || null;
  const selectedMissingReason = selectedReport
    ? null
    : missingRole?.missingReason || "No validated workflow report has been recorded yet.";
  return {
    roles: roleModels,
    olderReports,
    selectedReport,
    selectedMissingReason,
    selectedExpectedMissing,
    coverage,
  };
}

function relativeTime(value, now = Date.now()) {
  const at = Date.parse(value || "");
  if (!Number.isFinite(at)) return "—";
  const seconds = Math.round((now - at) / 1000);
  const future = seconds < 0;
  const absolute = Math.abs(seconds);
  const [amount, unit] = absolute < 60
    ? [absolute, "s"]
    : absolute < 3600
      ? [Math.floor(absolute / 60), "m"]
      : absolute < 86400
        ? [Math.floor(absolute / 3600), "h"]
        : [Math.floor(absolute / 86400), "d"];
  return future ? `in ${amount}${unit}` : `${amount}${unit} ago`;
}

function timelineTime(value, now = Date.now()) {
  const date = new Date(value || "");
  if (!Number.isFinite(date.getTime())) return "—";
  const current = new Date(now);
  const sameDay = date.getFullYear() === current.getFullYear()
    && date.getMonth() === current.getMonth()
    && date.getDate() === current.getDate();
  const local = sameDay
    ? date.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", hour12: false})
    : date.toLocaleString([], {month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false});
  return `${local} · ${relativeTime(value, now)}`;
}

function fixedDuration(startedAt, endedAt) {
  const started = Date.parse(startedAt || "");
  const ended = Date.parse(endedAt || "");
  if (!Number.isFinite(started) || !Number.isFinite(ended) || ended < started) return null;
  const seconds = Math.floor((ended - started) / 1000);
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  if (hours) return `${hours}h ${minutes}m`;
  if (minutes) return `${minutes}m`;
  return `${seconds}s`;
}

function tags(values) {
  const list = el("div", null, "agent-tags detail-agent-tags");
  for (const value of Array.isArray(values) ? values.filter(Boolean) : []) {
    list.append(el("span", value, "agent-tag"));
  }
  return list;
}

function detailCard(title, {id = null, className = ""} = {}) {
  const section = el("section", null, `detail-section detail-card${className ? ` ${className}` : ""}`);
  if (id) section.id = id;
  if (title) section.append(el("h3", title));
  return section;
}

function operationalField(label, value, className = "") {
  const field = el("span", null, "operational-state-field" + (className ? " " + className : ""));
  field.append(el("b", label), el("span", value || "—"));
  return field;
}

function operationalStateSection(detail, endpoints = []) {
  const section = detailCard("Operational state", {id: "task-overview", className: "operational-state-card"});
  const placement = taskPlacement(detail, endpoints);
  const grid = el("div", null, "operational-state-grid");
  const state = [detail.status, detail.availability].filter(Boolean).join(" · ");
  grid.append(operationalField("State", state || "Unknown"));

  if (detail.task_mode === "independent") {
    grid.append(operationalField(
      "Affinity",
      placement.affinity ? placement.affinity.label : "Pool default",
      placement.affinity ? "is-affinity" : "",
    ));
  } else {
    grid.append(operationalField(
      "Requested",
      placement.requested ? placement.requested.label : "Pool default",
      placement.relocated ? "is-requested" : "",
    ));
  }

  grid.append(operationalField(
    "Execution",
    placement.actual ? placement.actual.label : "Not allocated",
    placement.relocated ? "is-relocated" : "",
  ));
  grid.append(operationalField("Active role", detail.active_role || "None"));
  grid.append(operationalField("Action", detail.active_action || "None"));
  if (detail.model_preference || detail.thinking_effort) {
    const modelText = [detail.model_preference || "5.6", detail.thinking_effort || "xhigh"].join(" · ");
    grid.append(operationalField("Model / effort", modelText));
  }

  const dependencyCount = (detail.dependencies || []).length;
  if (dependencyCount) {
    grid.append(operationalField(
      "Dependencies",
      dependencyCount + " parent" + (dependencyCount === 1 ? "" : "s"),
    ));
  }

  const reportCount = (detail.reports || []).length + (detail.maintenance_reports || []).length;
  const eventCount = Number(detail.timeline_total || (detail.timeline || []).length || 0);
  grid.append(operationalField("Evidence", reportCount + " reports · " + eventCount + " events"));
  section.append(grid);

  const reason = detail.waiting_reason || detail.primary_problem?.message || null;
  if (reason) {
    const explanation = el("p", reason, "operational-state-reason");
    if (detail.primary_problem?.code || detail.block_code) {
      explanation.prepend(el("strong", (detail.primary_problem?.code || detail.block_code) + " · "));
    }
    section.append(explanation);
  }
  return section;
}

function rolesSection(detail, selectedRole, endpoints = []) {
  const roles = detailCard("Roles / tabs", {id: "task-roles", className: "roles-card"});
  const roleList = el("div", null, "role-list");
  const orderedRoles = (detail.roles || []).map((role, index) => ({
    role,
    index,
    unallocated: role.status === "unallocated" && !role.chat_url,
  })).sort((left, right) => Number(left.unallocated) - Number(right.unallocated) || left.index - right.index);
  let unallocatedLabelAdded = false;
  for (const item of orderedRoles) {
    const role = item.role;
    if (item.unallocated && !unallocatedLabelAdded) {
      roleList.append(el("p", "Not allocated", "role-group-label"));
      unallocatedLabelAdded = true;
    }
    const selected = role.logical_role === selectedRole;
    const row = el("article", null, `role-row${selected ? " selected" : ""}${item.unallocated ? " unallocated" : ""}`);
    const select = el("button", null, "role-select");
    select.type = "button";
    select.dataset.roleSelect = role.logical_role;
    select.dataset.taskId = detail.task_id;
    select.setAttribute("aria-pressed", String(selected));
    const identity = el("span", null, "role-identity");
    identity.append(el("strong", role.logical_role), el("span", role.physical_role, "role-physical"));
    if (role.browser_endpoint_id) {
      const browser = endpointIdentity(role.browser_endpoint_id, endpoints);
      identity.append(el("span", "Execution: " + (browser?.label || role.browser_endpoint_id), "role-physical"));
    }
    if (role.last_endpoint_id && role.last_endpoint_id !== role.browser_endpoint_id) {
      const previous = endpointIdentity(role.last_endpoint_id, endpoints);
      identity.append(el("span", "Previous: " + (previous?.label || role.last_endpoint_id), "role-physical"));
    }
    const availability = item.unallocated
      ? {label: "not allocated", className: "unallocated"}
      : role.online == null
        ? {label: "unknown", className: "unknown"}
        : role.online
          ? {label: "online", className: "online"}
          : {label: "offline", className: "offline"};
    select.append(identity, el("span", availability.label, `role-availability ${availability.className}`));
    row.append(select);

    const urlArea = el("div", null, "role-url-area");
    if (role.chat_url) {
      const url = el("code", role.chat_url, "role-url");
      url.title = role.chat_url;
      const actions = el("div", null, "role-url-actions");
      const open = el("a", "Open ↗", "role-url-action");
      open.href = role.chat_url;
      open.target = "_blank";
      open.rel = "noopener";
      const copy = el("button", "Copy URL", "role-url-action");
      copy.type = "button";
      copy.dataset.copyRoleUrl = role.chat_url;
      copy.dataset.taskId = detail.task_id;
      copy.dataset.role = role.logical_role;
      actions.append(open, copy);
      urlArea.append(url, actions);
    } else {
      urlArea.append(el("span", item.unallocated ? "No tab allocated" : "No conversation URL yet", "muted role-url-empty"));
    }
    if (detail.conversation_mode !== "temporary" && ["BLOCKED", "PAUSED", "INBOX"].includes(detail.status)) {
      const change = button("change_role_url", "Change URL", detail);
      change.dataset.role = role.logical_role;
      change.dataset.currentUrl = role.chat_url || "";
      urlArea.append(change);
    }
    row.append(urlArea);
    roleList.append(row);
  }
  roles.append(roleList);

  const input = selectedInput(detail, selectedRole);
  const inputRole = input?.logical_role || selectedRole || detail.active_role || "Role";
  const inputSection = el("details", null, "role-input-section role-input-disclosure");
  inputSection.dataset.disclosureKey = `role-input-${inputRole}`;
  const inputSummary = el("summary", null, "role-input-summary");
  const inputSummaryText = input?.input
    ? `${String(input.input).length.toLocaleString()} chars${input?.handoff ? " · handoff available" : ""}`
    : "No input available";
  inputSummary.append(
    el("strong", `${inputRole} input / handoff`),
    el("span", inputSummaryText, "muted"),
  );
  inputSection.append(inputSummary);
  const inputBody = el("div", null, "role-input-body");
  if (input?.input) inputBody.append(el("pre", input.input, "role-input"));
  else inputBody.append(el("p", "No input is available for this role.", "muted"));
  if (input?.handoff) inputBody.append(el("p", `Handoff: ${input.handoff}`, "handoff-label"));
  inputSection.append(inputBody);
  roles.append(inputSection);
  return roles;
}

function timelineSection(detail, timeline) {
  const section = detailCard("", {id: "task-timeline", className: "timeline-card"});
  const title = el("div", null, "section-inline");
  title.append(el("h3", "Timeline"));
  if (detail.timeline_total > timeline.length) {
    const more = el("button", "Load older");
    more.type = "button";
    more.dataset.loadTimeline = detail.task_id;
    title.append(more);
  }
  section.append(title);
  const list = el("ol", null, "timeline");
  for (const item of timeline) {
    const row = el("li");
    const time = el("time", timelineTime(item.at));
    if (item.at) {
      time.dateTime = item.at;
      time.title = item.at;
      time.dataset.timeAt = item.at;
    }
    row.append(time, el("strong", item.kind || item.level || item.status || "EVENT"));
    row.append(el("p", item.message || item.status || ""));
    list.append(row);
  }
  section.append(list);
  return section;
}

export function independentDeleteDisabled(agent = {}, active = false) {
  return Boolean(agent.is_builtin) || Boolean(active);
}

function independentControls(detail) {
  const controls = el("div", null, "control-grid independent-controls");
  const agent = detail.agent || {};
  const enabled = agent.enabled !== false;
  const active = Boolean(agent.trigger_type);
  const inFlight = ["sending", "sent", "waiting"].includes(detail.active_hop?.state);
  const tabOpen = Boolean(agent.tab_open);

  controls.append(independentButton("run-task", "Run task", detail, {disabled: active || !enabled}));
  controls.append(button(enabled ? "pause" : "resume", enabled ? "Pause" : "Enable", detail));
  controls.append(button("reset", "Reset", detail, {disabled: !active}));
  controls.append(independentButton("settings", "Settings", detail));
  controls.append(independentButton("delete", "Delete", detail, {
    disabled: independentDeleteDisabled(agent, active),
  }));
  controls.append(button("open_tab", "Open tab", detail, {disabled: tabOpen, emphasized: !tabOpen}));
  controls.append(button("close_tab", "Close tab", detail, {disabled: !tabOpen || inFlight, emphasized: tabOpen && !inFlight}));
  return controls;
}

function independentOverview(detail, timeline, selectedRole, endpoints) {
  const fragment = document.createDocumentFragment();
  const agent = detail.agent || {};
  const operational = operationalStateSection(detail, endpoints);
  operational.append(independentControls(detail));
  fragment.append(operational);
  const section = el("section", null, "detail-section independent-overview");
  section.append(el("h3", "Independent Agent"));
  const prompt = agent.system_prompt || detail.task_text || "No system prompt projected.";
  section.append(el("pre", prompt, "task-text"));
  if ((agent.tags || []).length) section.append(tags(agent.tags));

  const maxTurns = Number(agent.max_cycles) === 0 ? "Unlimited" : String(agent.max_cycles ?? 0);
  const context = el("div", null, "agent-detail-grid");
  context.append(
    el("span", `Name: ${agent.name || detail.team}`),
    el("span", `Generation: ${agent.generation || 1}`),
    el("span", `Trigger: ${agent.trigger_type || "waiting"}`),
    el("span", `Target: ${agent.target_team || "—"}`),
    el("span", `Task: ${agent.target_task_id || "—"}`),
    el("span", `Max turns per job: ${maxTurns}`),
  );
  section.append(context);
  fragment.append(section);

  if (detail.primary_problem) {
    const problem = el("section", null, "problem-box");
    problem.append(el("strong", detail.primary_problem.code || detail.primary_problem.kind));
    problem.append(el("p", detail.primary_problem.message));
    fragment.append(problem);
  }

  const tabState = el("p", null, "tab-state-help");
  if (agent.tab_open) {
    const keepOpen = agent.tab_keep_open_until
      ? ` Idle keep-open until ${agent.tab_keep_open_until}.`
      : " The tab remains available for the configured idle keep-open window.";
    tabState.textContent = `Tab is open.${keepOpen} Close tab acts immediately when no send is in flight.`;
  } else {
    tabState.textContent = "Tab is closed. Open tab keeps it available for up to 10 idle minutes when the backend contract is active.";
  }
  fragment.append(tabState);
  fragment.append(rolesSection(detail, selectedRole, endpoints), timelineSection(detail, timeline));
  return fragment;
}

function independentHistory(detail) {
  const section = el("section", null, "detail-section independent-history");
  const items = detail.independent_history || [];
  if (!items.length) {
    section.append(el("p", "No lifecycle records for this agent.", "muted"));
    return section;
  }
  const list = el("div", null, "history-list");
  for (const item of items) {
    const article = el("article", null, "history-card");
    article.append(el("strong", `Generation ${item.generation || "—"} · ${item.status || "UNKNOWN"}`));
    const endedAt = item.completed_at || item.stopped_at || null;
    const duration = fixedDuration(item.started_at, endedAt);
    const meta = [item.task_id, endedAt || item.updated_at || item.created_at, duration ? `Duration ${duration}` : null]
      .filter(Boolean).join(" · ");
    article.append(el("p", meta || "—", "muted"));
    const outcome = item.last_outcome;
    if (outcome?.summary || outcome?.outcome) {
      article.append(el("p", [outcome.outcome, outcome.summary].filter(Boolean).join(" · ")));
    }
    list.append(article);
  }
  section.append(list);
  return section;
}

export function reportBody(report, reportBodies) {
  if (report?.availability === "remote_unmirrored") {
    return "Report stored on remote execution host / not mirrored.";
  }
  if (report?.availability === "unavailable") {
    return "Report is unavailable on this dashboard host.";
  }
  const key = reportSelectionKey(report);
  const loaded = key ? reportBodies.get(key) : null;
  if (loaded?.status === "ready") return loaded.body;
  if (loaded?.status === "error") return `Report load failed: ${loaded.error}`;
  if (report?.content || report?.message) return report.content || report.message;
  return "Loading report body…";
}

function reportLink(report) {
  if (!report?.url) return null;
  const link = el("a", "Open raw report");
  link.href = report.url;
  link.target = "_blank";
  link.rel = "noopener";
  return link;
}

function independentReports(detail, reportBodies) {
  const section = el("section", null, "detail-section independent-reports");
  const reports = [...(detail.reports || []), ...(detail.maintenance_reports || [])];
  if (!reports.length) {
    section.append(el("p", "No reports for this agent.", "muted"));
    return section;
  }
  const list = el("div", null, "history-list");
  for (const report of reports) {
    const article = el("article", null, "history-card");
    article.append(el("strong", report.summary || report.outcome || report.role || "Report"));
    const link = reportLink(report);
    if (link) article.append(link);
    article.append(el("pre", reportBody(report, reportBodies), "task-text"));
    list.append(article);
  }
  section.append(list);
  return section;
}

function detailTabs(detail, selectedTab, items, ariaLabel, independent = false) {
  const tabs = el("div", null, "independent-tabs detail-tabs");
  tabs.setAttribute("role", "tablist");
  tabs.setAttribute("aria-label", ariaLabel);
  for (const [id, label] of items) {
    const tab = el("button", label);
    tab.type = "button";
    tab.dataset.detailTab = id;
    if (independent) tab.dataset.independentTab = id;
    tab.dataset.taskId = detail.task_id;
    tab.setAttribute("role", "tab");
    tab.setAttribute("aria-selected", String(selectedTab === id));
    if (selectedTab === id) tab.classList.add("selected");
    tabs.append(tab);
  }
  return tabs;
}

function independentTabs(detail, selectedTab) {
  return detailTabs(
    detail,
    selectedTab,
    [["overview", "Overview"], ["history", "History"], ["reports", "Reports"]],
    "Independent agent detail",
    true,
  );
}

function workflowTabs(detail, selectedTab) {
  const model = workflowReportModel(detail);
  const tabs = detailTabs(
    detail,
    selectedTab,
    [["overview", "Overview"], ["live", "Live transcript"], ["reports", `Reports ${model.coverage}`]],
    "Workflow task detail",
  );
  tabs.classList.add("workflow-detail-tabs");
  return tabs;
}

function workflowReports(detail, selectedRole, selectedReportUrl, reportBodies) {
  const section = detailCard("Reports", {id: "task-reports", className: "workflow-reports"});
  const model = workflowReportModel(detail, selectedRole, selectedReportUrl);
  const layout = el("div", null, "workflow-report-layout");
  const navigator = el("div", null, "report-role-nav");
  const content = el("div", null, "workflow-report-content");
  for (const item of model.roles) {
    const role = el("button", null, `report-role${item.role === model.selectedReport?._logicalRole ? " selected" : ""}`);
    role.type = "button";
    role.disabled = !item.current;
    role.dataset.taskId = detail.task_id;
    role.append(el("strong", item.role));
    role.append(el("span", item.current ? `Turn ${item.current.turn ?? "—"}` : item.missingReason));
    const currentReportKey = reportSelectionKey(item.current);
    if (currentReportKey) {
      role.dataset.reportSelect = currentReportKey;
      role.dataset.reportRole = item.role;
    }
    navigator.append(role);
  }
  layout.append(navigator, content);
  section.append(layout);

  const report = model.selectedReport;
  if (!report) {
    content.append(el("p", model.selectedMissingReason, "muted report-missing-reason"));
  } else {
    const reader = el("article", null, "report-reader");
    const meta = [report._logicalRole || report.role, `Turn ${report.turn ?? "—"}`, report.created_at].filter(Boolean).join(" · ");
    reader.append(el("strong", meta || "Report"));
    const link = reportLink(report);
    if (link) reader.append(link);
    reader.append(el("pre", reportBody(report, reportBodies), "task-text report-body"));
    content.append(reader);
  }

  if (model.olderReports.length) {
    const older = el("details", null, "older-reports");
    older.append(el("summary", `Older reports (${model.olderReports.length})`));
    const list = el("div", null, "older-report-list");
    for (const item of model.olderReports) {
      const select = el("button", null, "older-report");
      select.type = "button";
      select.dataset.taskId = detail.task_id;
      select.dataset.reportSelect = reportSelectionKey(item) || "";
      select.dataset.reportRole = item._logicalRole || "";
      select.append(el("strong", `${item._logicalRole} · Turn ${item.turn ?? "—"}`));
      if (item.created_at) select.append(el("span", item.created_at));
      list.append(select);
    }
    older.append(list);
    content.append(older);
  }
  return section;
}

function dependencySection(detail) {
  const dependencies = detail.dependencies || [];
  if (!dependencies.length) return null;
  const section = detailCard("", {className: "dependencies-card"});
  section.append(el("h3", dependencies.length === 1 ? "Parent" : "Parents"));
  const list = el("div", null, "history-list");
  for (const dependency of dependencies) {
    const row = el("article", null, "history-card");
    row.append(el("strong", dependency.team || dependency.task_id));
    const remove = el("button", "Remove");
    remove.type = "button";
    remove.dataset.removeParent = dependency.task_id;
    remove.dataset.taskId = detail.task_id;
    remove.dataset.version = String(detail.version || 0);
    row.append(remove);
    list.append(row);
  }
  section.append(list);
  return section;
}

function liveValue(value) {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

function workflowLive(detail, selectedRole, liveState = {}) {
  const section = detailCard("Live transcript", {id: "task-live", className: "live-audit"});
  const role = selectedRole || detail.active_role || null;
  const selected = (detail.roles || []).find(item => item.logical_role === role) || null;
  const header = el("div", null, "live-audit-head");
  const identity = el("div", null, "live-audit-identity");
  identity.append(el("strong", role || "All roles"));
  identity.append(el("span", selected?.chat_url || "No conversation URL", "muted"));
  header.append(identity);
  const liveControls = el("div", null, "live-stream-controls");
  const follow = el("button", "Follow active role", "role-url-action");
  follow.type = "button";
  follow.dataset.followActiveRole = "";
  follow.dataset.taskId = detail.task_id;
  follow.disabled = detail.status !== "RUNNING" || !detail.active_role;
  liveControls.append(follow);
  const jumpLatest = el("button", "Jump to latest", "role-url-action live-jump-latest");
  jumpLatest.type = "button";
  jumpLatest.dataset.liveJumpLatest = "";
  jumpLatest.hidden = true;
  liveControls.append(jumpLatest);
  header.append(liveControls);
  if (selected?.chat_url) {
    const actions = el("div", null, "role-url-actions");
    const open = el("a", "Open ↗", "role-url-action");
    open.href = selected.chat_url;
    open.target = "_blank";
    open.rel = "noopener";
    const copy = el("button", "Copy URL", "role-url-action");
    copy.type = "button";
    copy.dataset.copyRoleUrl = selected.chat_url;
    copy.dataset.taskId = detail.task_id;
    copy.dataset.role = role || "";
    actions.append(open, copy);
    header.append(actions);
  }
  section.append(header);
  section.append(el(
    "p",
    "User-visible ChatGPT messages are captured from the exact owned page. Partial assistant text is updated in place; terminal Listen replaces it with the final text. Audit signals remain available below.",
    "live-audit-help",
  ));

  const rawItems = liveState.items || [];
  const transcript = new Map();
  if (!Array.isArray(liveState.messages)) {
    for (const event of rawItems) {
      if (String(event.source || "").toUpperCase() !== "TRANSCRIPT") continue;
      const values = event.values || {};
      const messageId = String(values.message_id || "").trim();
      const author = String(values.author || "assistant").toLowerCase();
      const turnId = String(values.turn_id || "").trim();
      const messageText = String(values.text || "");
      const transcriptKey = messageId || (author && turnId ? author + ":" + turnId : "");
      if (!transcriptKey || !messageText) continue;
      transcript.set(transcriptKey, {
        key: transcriptKey,
        author,
        messageId: messageId || null,
        turnId: turnId || null,
        text: messageText,
        textLength: Number(values.text_length || messageText.length),
        complete: values.complete !== false,
        at: event.at,
        atEpoch: Number(event.at_epoch || Date.parse(event.at || "") / 1000 || 0),
      });
    }
  }
  const messages = Array.isArray(liveState.messages)
    ? liveState.messages
    : [...transcript.values()].sort((a, b) => a.atEpoch - b.atEpoch);

  const transcriptSlot = el("div", null, "live-transcript-slot");
  transcriptSlot.dataset.liveTranscriptSlot = "";
  if (liveState.status === "loading" && !rawItems.length && !messages.length) {
    transcriptSlot.append(el("p", "Loading live transcript…", "muted"));
  } else if (!messages.length) {
    transcriptSlot.append(el("p", "No transcript messages have been captured for this role yet.", "muted"));
  } else {
    const transcriptList = el("div", null, "live-transcript-list");
    transcriptList.dataset.liveTranscriptList = "";
    for (const message of messages) {
      const card = el("article", null, "live-transcript-message transcript-" + message.author);
      card.dataset.liveMessageKey = message.key || message.messageId || (message.author + ":" + message.turnId);
      const head = el("div", null, "live-transcript-head");
      const label = message.author === "user" ? "USER" : message.author.toUpperCase();
      const time = el("time", timelineTime(message.at));
      if (message.at) {
        time.dateTime = message.at;
        time.title = message.at;
        time.dataset.timeAt = message.at;
      }
      head.append(
        el("strong", label),
        time,
        el("span", message.complete ? "complete" : "streaming", "transcript-state " + (message.complete ? "complete" : "streaming")),
      );
      card.append(head);
      const collapseUser = message.author === "user" && message.text.length > 420;
      if (collapseUser) {
        const disclosure = el("details", null, "live-transcript-disclosure");
        disclosure.dataset.disclosureKey = "transcript-" + (message.key || message.messageId || message.turnId);
        const summary = el("summary", null, "live-transcript-summary");
        summary.append(
          el("pre", message.text, "live-transcript-text live-transcript-preview"),
          el("span", "Show more", "live-transcript-more"),
          el("span", "Show less", "live-transcript-less"),
        );
        disclosure.append(summary, el("pre", message.text, "live-transcript-text live-transcript-full"));
        card.append(disclosure);
      } else {
        card.append(el("pre", message.text, "live-transcript-text"));
      }
      if (message.textLength > message.text.length) {
        card.append(el(
          "p",
          "Showing " + message.text.length.toLocaleString() + " of " + message.textLength.toLocaleString() + " characters.",
          "muted live-transcript-truncated",
        ));
      }
      card.dataset.liveSignature = JSON.stringify([
        message.text, message.textLength, message.complete, message.at,
      ]);
      transcriptList.append(card);
    }
    transcriptSlot.append(transcriptList);
  }
  section.append(transcriptSlot);

  const auditItems = Array.isArray(liveState.audit)
    ? liveState.audit
    : rawItems.filter(event => String(event.source || "").toUpperCase() !== "TRANSCRIPT");
  const audit = el("details", null, "live-audit-signals");
  audit.dataset.disclosureKey = "live-audit-signals";
  audit.open = true;
  audit.append(el("summary", "Audit signals · " + auditItems.length));
  const auditBody = el("div", null, "live-audit-signals-body");
  const sourceHelp = {
    DOM: "Observed semantic page state",
    LISTEN: "Detected response or transport activity",
    CTRL: "Controller state transition",
    ACTION: "Browser or controller action",
  };
  const sourceCounts = Object.create(null);
  for (const event of auditItems) {
    const source = String(event.source || "EVENT").toUpperCase();
    sourceCounts[source] = (sourceCounts[source] || 0) + 1;
  }
  const legend = el("div", null, "live-legend");
  for (const source of ["DOM", "LISTEN", "CTRL", "ACTION"]) {
    const chip = el("span", source, "live-source source-" + source.toLowerCase());
    chip.dataset.liveSourceCount = source;
    chip.append(el("b", String(sourceCounts[source] || 0)));
    chip.title = sourceHelp[source];
    legend.append(chip);
  }
  auditBody.append(legend);
  if (liveState.error) {
    auditBody.append(el("p", "Live telemetry unavailable: " + liveState.error, "live-error"));
  }
  if (!auditItems.length) {
    auditBody.append(el("p", "No audit signals have been captured for this role yet.", "muted"));
  } else {
    const list = el("div", null, "live-event-list");
    list.dataset.liveAuditList = "";
    for (const event of [...auditItems].reverse()) {
      const card = el("article", null, "live-event");
      card.dataset.liveEventId = event.event_id || JSON.stringify([event.at, event.source, event.kind]);
      const top = el("div", null, "live-event-head");
      const time = el("time", timelineTime(event.at));
      if (event.at) {
        time.dateTime = event.at;
        time.title = event.at;
        time.dataset.timeAt = event.at;
      }
      top.append(
        time,
        el("span", event.source || "EVENT", "live-source source-" + String(event.source || "event").toLowerCase()),
        el("strong", event.kind || "event"),
      );
      card.append(top);
      const changes = event.changes && typeof event.changes === "object" ? Object.entries(event.changes) : [];
      if (changes.length) {
        const grid = el("dl", null, "live-change-grid");
        for (const [field, change] of changes) {
          grid.append(el("dt", field), el("dd", liveValue(change?.from) + " → " + liveValue(change?.to)));
        }
        card.append(grid);
      } else if (event.values && Object.keys(event.values).length) {
        const grid = el("dl", null, "live-change-grid live-values-grid");
        for (const [field, value] of Object.entries(event.values)) {
          if (value === null || value === undefined || value === "") continue;
          grid.append(el("dt", field), el("dd", liveValue(value)));
        }
        card.append(grid);
      }
      const meta = [event.team, event.task_id, event.role, event.page_id, event.request_id]
        .filter(Boolean).join(" · ");
      if (meta || event.detail) {
        const details = el("details", null, "live-event-details");
        details.append(el("summary", "Details"));
        const body = el("div", null, "live-event-details-body");
        if (meta) body.append(el("p", meta, "live-event-meta"));
        if (event.detail) body.append(el("p", event.detail, "live-event-detail"));
        details.append(body);
        card.append(details);
      }
      list.append(card);
    }
    auditBody.append(list);
  }
  audit.append(auditBody);
  section.append(audit);
  return section;
}

function directLiveChild(node, className) {
  return [...node.children].find(child => child.classList.contains(className)) || null;
}

export function patchLiveMessageNode(currentNode, nextNode) {
  currentNode.className = nextNode.className;
  currentNode.dataset.liveMessageKey = nextNode.dataset.liveMessageKey;
  currentNode.dataset.liveSignature = nextNode.dataset.liveSignature;

  const currentHead = directLiveChild(currentNode, "live-transcript-head");
  const nextHead = directLiveChild(nextNode, "live-transcript-head");
  if (!currentHead || !nextHead) {
    currentNode.replaceChildren(...nextNode.childNodes);
    return;
  }

  const currentLabel = currentHead.querySelector("strong");
  const nextLabel = nextHead.querySelector("strong");
  if (currentLabel && nextLabel) currentLabel.textContent = nextLabel.textContent;

  const currentTime = currentHead.querySelector("time");
  const nextTime = nextHead.querySelector("time");
  if (currentTime && nextTime) {
    currentTime.textContent = nextTime.textContent;
    currentTime.dateTime = nextTime.dateTime;
    currentTime.title = nextTime.title;
    if (nextTime.dataset.timeAt !== undefined) currentTime.dataset.timeAt = nextTime.dataset.timeAt;
    else delete currentTime.dataset.timeAt;
  }

  const currentState = currentHead.querySelector(".transcript-state");
  const nextState = nextHead.querySelector(".transcript-state");
  if (currentState && nextState) {
    currentState.textContent = nextState.textContent;
    currentState.className = nextState.className;
  }

  const currentDisclosure = directLiveChild(currentNode, "live-transcript-disclosure");
  const nextDisclosure = directLiveChild(nextNode, "live-transcript-disclosure");
  const currentText = directLiveChild(currentNode, "live-transcript-text");
  const nextText = directLiveChild(nextNode, "live-transcript-text");
  if (currentDisclosure && nextDisclosure) {
    currentDisclosure.dataset.disclosureKey = nextDisclosure.dataset.disclosureKey;
    const currentPreview = currentDisclosure.querySelector(".live-transcript-preview");
    const nextPreview = nextDisclosure.querySelector(".live-transcript-preview");
    const currentFull = currentDisclosure.querySelector(".live-transcript-full");
    const nextFull = nextDisclosure.querySelector(".live-transcript-full");
    if (currentPreview && nextPreview) currentPreview.textContent = nextPreview.textContent;
    if (currentFull && nextFull) currentFull.textContent = nextFull.textContent;
  } else if (currentText && nextText) {
    currentText.textContent = nextText.textContent;
    currentText.className = nextText.className;
  } else {
    const currentBody = currentDisclosure || currentText;
    const nextBody = nextDisclosure || nextText;
    if (currentBody && nextBody) currentBody.replaceWith(nextBody);
    else if (currentBody) currentBody.remove();
    else if (nextBody) currentNode.append(nextBody);
  }

  const currentTruncated = directLiveChild(currentNode, "live-transcript-truncated");
  const nextTruncated = directLiveChild(nextNode, "live-transcript-truncated");
  if (currentTruncated && nextTruncated) {
    currentTruncated.textContent = nextTruncated.textContent;
    currentTruncated.className = nextTruncated.className;
  } else if (currentTruncated) {
    currentTruncated.remove();
  } else if (nextTruncated) {
    currentNode.append(nextTruncated);
  }
}

export function reconcileLiveList(currentList, nextList, keyName) {
  const existing = new Map(
    [...currentList.children].map(node => [node.dataset[keyName], node]),
  );
  let cursor = currentList.firstChild;
  for (const nextNode of [...nextList.children]) {
    const key = nextNode.dataset[keyName];
    let currentNode = existing.get(key);
    if (currentNode) {
      existing.delete(key);
      if (
        keyName === "liveMessageKey"
        && currentNode.dataset.liveSignature !== nextNode.dataset.liveSignature
      ) {
        patchLiveMessageNode(currentNode, nextNode);
      }
    } else {
      currentNode = nextNode;
    }
    if (currentNode !== cursor) currentList.insertBefore(currentNode, cursor);
    cursor = currentNode.nextSibling;
  }
  for (const node of existing.values()) node.remove();
}

function patchWorkflowLive(root, currentLive, detail, selectedRole, liveState) {
  const nextLive = workflowLive(detail, selectedRole, liveState);
  const nearBottom = root.scrollHeight - root.scrollTop - root.clientHeight < 80;
  const oldMessageCount = currentLive.querySelectorAll("[data-live-message-key]").length;
  const oldAuditCount = currentLive.querySelectorAll("[data-live-event-id]").length;

  const currentSlot = currentLive.querySelector("[data-live-transcript-slot]");
  const nextSlot = nextLive.querySelector("[data-live-transcript-slot]");
  const currentMessages = currentSlot?.querySelector("[data-live-transcript-list]");
  const nextMessages = nextSlot?.querySelector("[data-live-transcript-list]");
  if (currentSlot && nextSlot) {
    if (currentMessages && nextMessages) {
      reconcileLiveList(currentMessages, nextMessages, "liveMessageKey");
    } else if (currentSlot.innerHTML !== nextSlot.innerHTML) {
      currentSlot.replaceChildren(...nextSlot.childNodes);
    }
  }

  const currentAudit = currentLive.querySelector(".live-audit-signals");
  const nextAudit = nextLive.querySelector(".live-audit-signals");
  if (currentAudit && nextAudit) {
    const currentSummary = currentAudit.querySelector(":scope > summary");
    const nextSummary = nextAudit.querySelector(":scope > summary");
    if (currentSummary && nextSummary) currentSummary.textContent = nextSummary.textContent;
    for (const chip of nextAudit.querySelectorAll("[data-live-source-count]")) {
      const source = chip.dataset.liveSourceCount;
      const currentChip = currentAudit.querySelector(`[data-live-source-count="${source}"]`);
      if (currentChip) currentChip.querySelector("b").textContent = chip.querySelector("b").textContent;
    }
    const currentList = currentAudit.querySelector("[data-live-audit-list]");
    const nextList = nextAudit.querySelector("[data-live-audit-list]");
    if (currentList && nextList) {
      reconcileLiveList(currentList, nextList, "liveEventId");
    } else {
      const currentBody = currentAudit.querySelector(".live-audit-signals-body");
      const nextBody = nextAudit.querySelector(".live-audit-signals-body");
      if (currentBody && nextBody) {
        const wasOpen = currentAudit.open;
        currentBody.replaceChildren(...nextBody.childNodes);
        currentAudit.open = wasOpen;
      }
    }
  }

  const newMessageCount = currentLive.querySelectorAll("[data-live-message-key]").length;
  const newAuditCount = currentLive.querySelectorAll("[data-live-event-id]").length;
  const jump = currentLive.querySelector("[data-live-jump-latest]");
  if (nearBottom) {
    root.scrollTop = root.scrollHeight;
    if (jump) jump.hidden = true;
  } else if (jump && (newMessageCount > oldMessageCount || newAuditCount > oldAuditCount)) {
    jump.hidden = false;
  }
}

function scheduleWorkflowLivePatch(root, currentLive, detail, selectedRole, liveState, signature, liveSignature) {
  root._pendingLiveState = {currentLive, detail, selectedRole, liveState, signature, liveSignature};
  if (root._liveFrame) return;
  root._liveFrame = requestAnimationFrame(() => {
    root._liveFrame = null;
    const pending = root._pendingLiveState;
    root._pendingLiveState = null;
    if (!pending || !pending.currentLive.isConnected) return;
    patchWorkflowLive(root, pending.currentLive, pending.detail, pending.selectedRole, pending.liveState);
    root.dataset.signature = pending.signature;
    root.dataset.liveSignature = pending.liveSignature;
  });
}

export function browserControlFields(detail = {}) {
  const control = detail.browser_control || null;
  const waits = detail.async_continuations || (detail.async_continuation ? [detail.async_continuation] : []);
  const fields = [];
  if (control) {
    fields.push(["Stop visible", String(control.stop_visible)]);
    fields.push(["Retry visible", String(control.retry_visible)]);
    fields.push(["Allow prompts", `${control.permission_prompt_count || 0} visible · ${control.permission_click_count || 0} clicked`]);
    if (control.last_permission_click) {
      fields.push(["Last Allow", [control.last_permission_click.result, control.last_permission_click.at].filter(Boolean).join(" · ")]);
    }
    if (control.retry_decision) fields.push(["Retry decision", control.retry_decision.result || "—"]);
    if (control.controller_decision || control.controller_reason) {
      fields.push(["Controller decision", [control.controller_decision, control.controller_reason].filter(Boolean).join(" · ")]);
    }
    if (control.terminal_reconciliation) {
      const terminal = control.terminal_reconciliation;
      fields.push(["Terminal route", [terminal.result, terminal.source, terminal.route].filter(Boolean).join(" · ")]);
    }
  }
  for (const wait of waits) {
    fields.push(["Async WAIT", `${wait.continuation_id} · ${wait.state}`]);
    fields.push(["Callback", wait.callback ? [wait.callback.status, `exit ${wait.callback.exit_code ?? "—"}`].join(" · ") : "pending"]);
    fields.push(["Wake", wait.wake ? [wait.wake.status, wait.wake.code, wait.wake.reason].filter(Boolean).join(" · ") : "not scheduled"]);
  }
  return fields;
}

function browserControlSection(detail) {
  const fields = browserControlFields(detail);
  if (!fields.length) return null;
  const section = detailCard("Browser control / WAIT", {className: "operational-state-card"});
  const grid = el("div", null, "operational-state-grid");
  for (const [label, value] of fields) grid.append(operationalField(label, value));
  section.append(grid);
  return section;
}

function workflowControlButton(detail, action, label) {
  const eligibility = detail.control_eligibility?.[action] || {
    eligible: false,
    reason: "Control eligibility is unavailable; refresh task state.",
  };
  const replaced = ["restart_team", "restart_role"].includes(action) && Boolean(detail.replacement_task_id);
  const disabled = replaced || (action !== "restart_role" && eligibility.eligible !== true);
  return button(action, label, detail, {
    disabled,
    reason: replaced ? "This team already has a replacement." : eligibility.reason || null,
    requiresConfirmation: Boolean(eligibility.requires_confirmation),
  });
}

function workflowOverview(detail, timeline, selectedRole, endpoints) {
  const fragment = document.createDocumentFragment();
  const operations = operationalStateSection(detail, endpoints);
  const controls = el("div", null, "control-grid");
  if (detail.status === "RUNNING") controls.append(changeGoalButton(detail));
  for (const [action, label] of [
    ["pause", "Pause"], ["retry", "Retry hop"],
    ["new_chat", "New chat"],
    ["open_tab", "Open tab"], ["route_plan", "Route PLAN"],
    ["stop", "Stop"], ["clear_team", "Clear team"],
    ["archive_worktree", "Archive worktree"],
  ]) {
    controls.append(workflowControlButton(detail, action, label));
  }
  operations.append(controls);
  fragment.append(operations);
  const dependencies = dependencySection(detail);
  if (dependencies) fragment.append(dependencies);
  const browserControl = browserControlSection(detail);
  if (browserControl) fragment.append(browserControl);

  const taskSection = detailCard("Task / goal", {className: "task-goal-section"});
  for (const block of taskGoalBlocks(detail)) {
    const details = el("details", null, "task-disclosure");
    details.dataset.disclosureKey = block.key;
    const summary = el("summary", null, "task-disclosure-summary");
    summary.append(
      el("strong", block.label, "task-disclosure-label"),
      el("span", block.text, "task-disclosure-preview"),
    );
    const toggle = el("span", null, "task-disclosure-toggle");
    toggle.append(
      el("span", "Show more", "task-disclosure-more"),
      el("span", "Show less", "task-disclosure-less"),
    );
    summary.append(toggle);
    details.append(summary, el("pre", block.text, "task-text"));
    taskSection.append(details);
  }
  const revisions = detail.goal_revisions || [];
  if (revisions.length) {
    const history = el("div", null, "goal-revision-list");
    history.append(el("h3", "Goal revisions"));
    for (const revision of revisions) {
      const item = el("article", null, "history-card");
      item.append(el("strong", `Revision ${revision.revision} · from hop ${revision.applies_from_hop_id}`));
      item.append(el("p", revision.changed_at || "", "muted"));
      item.append(el("pre", revision.goal || "", "task-text"));
      history.append(item);
    }
    taskSection.append(history);
  }
  fragment.append(taskSection);

  if (detail.primary_problem) {
    const problem = el("section", null, "problem-box");
    problem.append(el("strong", detail.primary_problem.code || detail.primary_problem.kind));
    problem.append(el("p", detail.primary_problem.message));
    fragment.append(problem);
  }

  fragment.append(rolesSection(detail, selectedRole, endpoints), timelineSection(detail, timeline));
  return fragment;
}

function workflowRecoveryControls(detail) {
  const fragment = document.createDocumentFragment();
  const controls = el("div", null, "control-grid");
  if (detail.control_eligibility?.increase_route_limits?.eligible
      && detail.control_eligibility?.resume?.eligible === false) {
    const used = detail.route_repair_count;
    const limit = detail.max_route_repairs;
    const recovery = workflowControlButton(detail, "increase_route_limits", "Increase repair limit");
    recovery.dataset.limitField = "max_route_repairs";
    recovery.dataset.minimumLimit = String(Math.max(used, limit) + 1);
    fragment.append(el("p", `Route repairs used: ${used}/${limit}. Increase the limit, then select Resume.`,
      "operational-state-reason"));
    controls.append(recovery);
  }
  controls.append(
    workflowControlButton(detail, "resume", "Resume"),
    workflowControlButton(detail, "restart_role", "Restart role"),
    workflowControlButton(detail, "restart_team", "Restart team"),
  );
  fragment.append(controls);
  return fragment;
}

function build(detail, timeline, selectedRole, selectedTab, selectedReportUrl, reportBodies, liveState, endpoints) {
  const fragment = document.createDocumentFragment();
  const agent = detail.task_mode === "independent" ? (detail.agent || {}) : null;
  const displayTitle = agent
    ? `Independent Agent · ${agent.name || detail.team || detail.task_id}`
    : (detail.task_title || detail.task_id);
  const head = el("div", null, "detail-head");
  const identity = el("div");
  identity.append(el("p", detail.status, "eyebrow"), el("h2", detail.team || detail.task_id));
  identity.append(el("p", displayTitle, "detail-subtitle"));
  head.append(identity, el("span", agent ? (agent.trigger_type ? "Active job" : "Idle") : (detail.active_role || "No active role"), "status-badge"));
  fragment.append(head);

  if (!agent) {
    const tab = ["overview", "live", "reports"].includes(selectedTab) ? selectedTab : "overview";
    fragment.append(workflowRecoveryControls(detail), workflowTabs(detail, tab));
    const panel = el("div", null, "independent-tab-panel");
    panel.setAttribute("role", "tabpanel");
    panel.append(tab === "reports"
      ? workflowReports(detail, selectedRole, selectedReportUrl, reportBodies)
      : tab === "live"
        ? workflowLive(detail, selectedRole, liveState)
        : workflowOverview(detail, timeline, selectedRole, endpoints));
    fragment.append(panel);
    return fragment;
  }

  const tab = ["overview", "history", "reports"].includes(selectedTab) ? selectedTab : "overview";
  fragment.append(independentTabs(detail, tab));
  const panel = el("div", null, "independent-tab-panel");
  panel.setAttribute("role", "tabpanel");
  if (tab === "history") panel.append(independentHistory(detail));
  else if (tab === "reports") panel.append(independentReports(detail, reportBodies));
  else panel.append(independentOverview(detail, timeline, selectedRole, endpoints));
  fragment.append(panel);
  return fragment;
}

function unavailable(taskId, status, error) {
  const state = status === "error" ? "error" : taskId ? "loading" : "empty";
  const wrapper = el("div", null, "detail-state");
  wrapper.dataset.detailState = state;
  if (taskId) wrapper.dataset.taskId = taskId;
  wrapper.append(el("p", "Task detail", "eyebrow"));
  if (state === "error") {
    wrapper.append(el("h2", "Detail unavailable"));
    wrapper.append(el("p", error || "The selected task detail could not be loaded."));
  } else if (state === "loading") {
    wrapper.append(el("h2", "Loading selected task"));
    wrapper.append(el("p", taskId));
  } else {
    wrapper.append(el("h2", "Select a task"));
    wrapper.append(el("p", "Task detail is loaded only after selection and remains stable while the dashboard polls."));
  }
  return wrapper;
}

export function renderTaskDetail(
  root,
  detail,
  timeline,
  selectedRole,
  selectedTaskId = null,
  status = "idle",
  error = null,
  selectedTab = "overview",
  selectedReportUrl = null,
  reportBodies = new Map(),
  reportRevision = 0,
  liveState = {},
  endpoints = [],
) {
  if (!detail || detail.task_id !== selectedTaskId) {
    const signature = JSON.stringify(["unavailable", selectedTaskId, status, error]);
    if (root.dataset.signature === signature) return;
    root._pendingRender = null;
    root.replaceChildren(unavailable(selectedTaskId, status, error));
    root.className = "surface task-detail empty-state";
    root.dataset.signature = signature;
    root.dataset.taskId = selectedTaskId || "";
    root.scrollTop = 0;
    return;
  }
  const endpointSignature = endpoints.map(endpoint => [
    endpoint.endpoint_id, endpoint.label, endpoint.health, endpoint.connected,
    endpoint.chatgpt_ready, endpoint.active_count, endpoint.capacity,
    endpoint.draining, endpoint.cooldown,
  ]);
  const baseSignature = JSON.stringify([
    detail.projection_sha256, detail.version, timeline, selectedRole,
    selectedTab, reportRevision, endpointSignature,
  ]);
  const liveSignature = JSON.stringify(liveState);
  const signature = JSON.stringify([baseSignature, liveSignature]);
  if (root.dataset.signature === signature) return;
  const sameTask = root.dataset.taskId === selectedTaskId;
  if (!sameTask) root._pendingRender = null;

  // Live telemetry updates only the live panel. It must not behave like an F5
  // of the task workspace and destroy tab/disclosure/scroll interaction state.
  if (
    sameTask
    && selectedTab === "live"
    && root.dataset.baseSignature === baseSignature
    && root.dataset.liveSignature !== liveSignature
  ) {
    const currentLive = root.querySelector("#task-live");
    if (currentLive) {
      const selection = window.getSelection();
      if (selection && !selection.isCollapsed && currentLive.contains(selection.anchorNode)) {
        root._pendingRender = () => renderTaskDetail(
          root, detail, timeline, selectedRole, selectedTaskId, status, error,
          selectedTab, selectedReportUrl, reportBodies, reportRevision, liveState, endpoints,
        );
        return;
      }
      scheduleWorkflowLivePatch(
        root, currentLive, detail, selectedRole, liveState, signature, liveSignature,
      );
      return;
    }
  }

  const selection = window.getSelection();
  if (sameTask && selection && !selection.isCollapsed && root.contains(selection.anchorNode)) {
    root._pendingRender = () => renderTaskDetail(
      root, detail, timeline, selectedRole, selectedTaskId, status, error,
      selectedTab, selectedReportUrl, reportBodies, reportRevision, liveState, endpoints,
    );
    return;
  }
  const previousDetails = sameTask
    ? [...root.querySelectorAll("details[data-disclosure-key]")]
    : [];
  const knownDisclosureKeys = new Set(previousDetails.map(details => details.dataset.disclosureKey));
  const openDisclosureKeys = new Set(
    previousDetails.filter(details => details.open).map(details => details.dataset.disclosureKey),
  );
  const scroll = root.scrollTop;
  root.replaceChildren(build(detail, timeline, selectedRole, selectedTab, selectedReportUrl, reportBodies, liveState, endpoints));
  if (sameTask) {
    for (const details of root.querySelectorAll("details[data-disclosure-key]")) {
      if (knownDisclosureKeys.has(details.dataset.disclosureKey)) {
        details.open = openDisclosureKeys.has(details.dataset.disclosureKey);
      }
    }
  }
  root.className = "panel";
  root.dataset.signature = signature;
  root.dataset.baseSignature = baseSignature;
  root.dataset.liveSignature = liveSignature;
  root.dataset.taskId = detail.task_id;
  root.scrollTop = scroll;
}

export function refreshTimelineTimes(root, now = Date.now()) {
  for (const node of root.querySelectorAll("[data-time-at]")) {
    node.textContent = timelineTime(node.dataset.timeAt, now);
  }
}

export function installSelectionResume(root) {
  document.addEventListener("selectionchange", () => {
    const selection = window.getSelection();
    if ((!selection || selection.isCollapsed) && root._pendingRender) {
      const render = root._pendingRender;
      root._pendingRender = null;
      render();
    }
  });
}
