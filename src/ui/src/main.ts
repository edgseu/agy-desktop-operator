import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";
import "./style.css";

interface WindowItem {
  stable_id: string;
  window_class: string;
  title: string;
}

interface AuditItem {
  timestamp: string;
  tool: string;
  window_class?: string | null;
  allowed: boolean;
  reason: string;
}

interface PendingApproval {
  approval_id: string;
  action: string;
  window_id?: string;
  window_class: string;
  summary: string;
  steps?: string[];
}

interface ControlState {
  freedom_level: number;
  mode: "watch" | "background";
  subagent_model: "inherit" | "flash" | "pro";
  read_clipboard_level?: number;
  scoped_windows: string[];
  stopped: boolean;
  human_takeover?: boolean;
  pending_approval: PendingApproval | null;
  approval_preview_uri?: string | null;
  background_session?: { running: boolean; wayland_display?: string; resolution?: string };
  windows?: WindowItem[];
  audit_entries?: AuditItem[];
}

const app = new App({ name: "Desktop Control", version: "0.2.0" }, {});
let state: ControlState = {
  freedom_level: 1,
  mode: "watch",
  subagent_model: "inherit",
  read_clipboard_level: 1,
  scoped_windows: [],
  stopped: false,
  human_takeover: false,
  pending_approval: null,
  windows: [],
  audit_entries: [],
};
let previewUri: string | null = null;
let autoPreviewTimer: number | null = null;
let syncTimer: number | null = null;
let syncing = false;

function esc(s: string): string {
  return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c] || c));
}

async function callAppTool(name: string, args: Record<string, unknown> = {}) {
  const res = await app.callServerTool({ name, arguments: args });
  if (res?.structuredContent) {
    return res.structuredContent as Record<string, unknown>;
  }
  const txt = res?.content?.find((c) => c.type === "text")?.text;
  return txt ? JSON.parse(txt) : {};
}

async function refreshState() {
  if (syncing) return;
  syncing = true;
  try {
    const next = await callAppTool("app_get_state");
    state = { ...state, ...(next as Partial<ControlState>) };
    render();
  } catch {
    // Host may have closed or disabled app_* tools.
  } finally {
    syncing = false;
  }
}

async function refreshPreview() {
  try {
    const res = await callAppTool("app_get_preview");
    previewUri = (res.data_uri as string | null) ?? null;
    render();
  } catch {
    // Ignore transient preview errors.
  }
}

function render() {
  const root = document.getElementById("app");
  if (!root) return;

  const levels = [
    { id: 0, label: "0 Observe" },
    { id: 1, label: "1 Approve" },
    { id: 2, label: "2 Scoped" },
    { id: 3, label: "3 Full Auto" },
  ];

  const bg = state.background_session;
  const wins = state.windows || [];
  const audits = state.audit_entries || [];
  const clipLevel = state.read_clipboard_level ?? 1;

  root.innerHTML = `
    <div class="card header">
      <div class="title">
        <span>Desktop Control</span>
        <span class="badge ${state.stopped ? "badge-stopped" : "badge-active"}">
          ${state.stopped ? "STOPPED" : state.human_takeover ? "TAKEOVER" : "ACTIVE"}
        </span>
      </div>
      <div class="row-actions">
        <button class="btn" id="btn-refresh">Refresh</button>
        ${
          state.stopped
            ? `<button class="btn btn-resume" id="btn-resume">Resume</button>`
            : `<button class="btn btn-stop" id="btn-stop">EMERGENCY STOP</button>`
        }
      </div>
    </div>

    ${
      state.pending_approval
        ? `<div class="card approval-card">
            <div class="label">Pending Approval (Level 1 — Synced with Omarchy HUD)</div>
            <div style="margin:6px 0;font-weight:600;">${esc(state.pending_approval.summary)}</div>
            ${
              state.pending_approval.steps && state.pending_approval.steps.length > 0
                ? `<ol style="margin:4px 0 8px 18px;padding:0;font-size:12px;">${state.pending_approval.steps
                    .map((s) => `<li>${esc(s)}</li>`)
                    .join("")}</ol>`
                : ""
            }
            ${
              state.approval_preview_uri
                ? `<img class="preview-img" style="max-height:180px;object-fit:contain;margin-bottom:8px;" src="${state.approval_preview_uri}" alt="Approval target" />`
                : ""
            }
            <div class="row-actions">
              <button class="btn btn-resume" id="btn-approve">Approve</button>
              ${
                state.pending_approval.window_class
                  ? `<button class="btn btn-primary" id="btn-trust-app">Trust ${esc(state.pending_approval.window_class)} (L2)</button>`
                  : ""
              }
              <button class="btn btn-stop" id="btn-deny">Deny</button>
            </div>
          </div>`
        : ""
    }

    <div class="card">
      <div class="label">Freedom Level</div>
      <div class="seg">
        ${levels
          .map(
            (l) =>
              `<button data-level="${l.id}" class="${state.freedom_level === l.id ? "active" : ""}">${l.label}</button>`
          )
          .join("")}
      </div>
    </div>

    <div class="card">
      <div class="header">
        <div class="label">Execution Mode</div>
        ${
          bg?.running
            ? `<button class="btn" id="btn-stop-bg">Stop Sway (${esc(bg.wayland_display || "headless")})</button>`
            : ""
        }
      </div>
      <div class="seg seg-2">
        <button data-mode="watch" class="${state.mode === "watch" ? "active" : ""}">Watch Live (Hyprland)</button>
        <button data-mode="background" class="${state.mode === "background" ? "active" : ""}">Background (Sway)</button>
      </div>
    </div>

    <div class="card">
      <div class="label">Subagent Model (desktop-operator)</div>
      <div class="seg seg-3">
        <button data-model="inherit" class="${state.subagent_model === "inherit" ? "active" : ""}">Inherit</button>
        <button data-model="flash" class="${state.subagent_model === "flash" ? "active" : ""}">Fast (flash)</button>
        <button data-model="pro" class="${state.subagent_model === "pro" ? "active" : ""}">High (pro)</button>
      </div>
    </div>

    <div class="card">
      <div class="label">Clipboard Read Privacy</div>
      <div class="seg seg-2">
        <button data-clip="1" class="${clipLevel === 1 ? "active" : ""}">Level 1 (Ask First)</button>
        <button data-clip="0" class="${clipLevel === 0 ? "active" : ""}">Level 0 (Instant)</button>
      </div>
    </div>

    ${
      state.freedom_level === 2
        ? `<div class="card">
            <div class="label">Scoped Windows (Level 2 Allowlist)</div>
            <div class="scope-list">
              ${
                wins.length === 0
                  ? `<div style="opacity:0.7;">No windows detected</div>`
                  : wins
                      .map((w) => {
                        const checked =
                          state.scoped_windows.includes(w.stable_id) ||
                          state.scoped_windows.includes(w.window_class);
                        return `<label class="scope-item">
                          <input type="checkbox" data-scope="${esc(w.stable_id)}" ${checked ? "checked" : ""} />
                          <span><strong>${esc(w.window_class)}</strong> — ${esc(w.title.slice(0, 36))}</span>
                        </label>`;
                      })
                      .join("")
              }
            </div>
          </div>`
        : ""
    }

    <div class="card">
      <div class="header">
        <div class="label">Live Preview</div>
        <div class="row-actions">
          <button class="btn" id="btn-preview">Refresh Preview</button>
          <button class="btn ${autoPreviewTimer ? "btn-primary" : ""}" id="btn-auto-preview">
            ${autoPreviewTimer ? "Auto: ON" : "Auto: OFF"}
          </button>
        </div>
      </div>
      ${
        previewUri
          ? `<img class="preview-img" src="${previewUri}" alt="Desktop preview" />`
          : `<div style="margin-top:6px;opacity:0.65;">No capture yet. Click Refresh Preview (live frame in Background Mode).</div>`
      }
    </div>

    <div class="card">
      <div class="label">Recent Audit Log</div>
      <div class="audit-list">
        ${
          audits.length === 0
            ? `<div style="opacity:0.65;">No actions recorded yet.</div>`
            : audits
                .slice(0, 15)
                .map(
                  (a) => `<div class="audit-row">
                    <span>${esc(a.tool)} (${esc(a.window_class || "-")})</span>
                    <span class="${a.allowed ? "ok" : "deny"}">${esc(a.reason)}</span>
                  </div>`
                )
                .join("")
        }
      </div>
    </div>
  `;

  document.getElementById("btn-refresh")?.addEventListener("click", () => void refreshState());
  document.getElementById("btn-stop")?.addEventListener("click", async () => {
    await callAppTool("app_emergency_stop");
    await refreshState();
  });
  document.getElementById("btn-resume")?.addEventListener("click", async () => {
    await callAppTool("app_resume");
    await refreshState();
  });
  document.getElementById("btn-stop-bg")?.addEventListener("click", async () => {
    await callAppTool("app_stop_background");
    await refreshState();
  });
  document.getElementById("btn-approve")?.addEventListener("click", async () => {
    if (!state.pending_approval) return;
    await callAppTool("app_resolve_approval", {
      approval_id: state.pending_approval.approval_id,
      approved: true,
      trust_app: false,
    });
    await refreshState();
  });
  document.getElementById("btn-trust-app")?.addEventListener("click", async () => {
    if (!state.pending_approval) return;
    await callAppTool("app_resolve_approval", {
      approval_id: state.pending_approval.approval_id,
      approved: true,
      trust_app: true,
    });
    await refreshState();
  });
  document.getElementById("btn-deny")?.addEventListener("click", async () => {
    if (!state.pending_approval) return;
    await callAppTool("app_resolve_approval", {
      approval_id: state.pending_approval.approval_id,
      approved: false,
      trust_app: false,
    });
    await refreshState();
  });
  document.getElementById("btn-preview")?.addEventListener("click", () => void refreshPreview());
  document.getElementById("btn-auto-preview")?.addEventListener("click", () => {
    if (autoPreviewTimer) {
      window.clearInterval(autoPreviewTimer);
      autoPreviewTimer = null;
    } else {
      void refreshPreview();
      autoPreviewTimer = window.setInterval(() => void refreshPreview(), 2500);
    }
    render();
  });

  root.querySelectorAll<HTMLButtonElement>("button[data-level]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const level = Number(btn.dataset.level);
      await callAppTool("app_set_policy", { freedom_level: level });
      await refreshState();
    });
  });

  root.querySelectorAll<HTMLButtonElement>("button[data-mode]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await callAppTool("app_set_policy", { mode: btn.dataset.mode });
      await refreshState();
    });
  });

  root.querySelectorAll<HTMLButtonElement>("button[data-model]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await callAppTool("app_set_policy", { subagent_model: btn.dataset.model });
      await refreshState();
    });
  });

  root.querySelectorAll<HTMLButtonElement>("button[data-clip]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await callAppTool("app_set_policy", { read_clipboard_level: Number(btn.dataset.clip) });
      await refreshState();
    });
  });

  root.querySelectorAll<HTMLInputElement>("input[data-scope]").forEach((cb) => {
    cb.addEventListener("change", async () => {
      const selected = Array.from(root.querySelectorAll<HTMLInputElement>("input[data-scope]:checked")).map(
        (el) => el.dataset.scope || ""
      );
      await callAppTool("app_set_policy", { scoped_windows: selected.filter(Boolean) });
      await refreshState();
    });
  });
}

// Register handlers BEFORE connect()
app.ontoolinput = () => {
  render();
};
app.ontoolresult = (result) => {
  if (result?.structuredContent) {
    state = { ...state, ...(result.structuredContent as Partial<ControlState>) };
  }
  render();
};
app.onhostcontextchanged = (ctx) => {
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

async function init() {
  render();
  await app.connect();
  const ctx = app.getHostContext();
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  await refreshState();
  // Lightweight auto-sync ONLY while the panel is visible (keeps panel + Omarchy HUD in lockstep).
  syncTimer = window.setInterval(() => {
    if (document.visibilityState === "visible") {
      void refreshState();
    }
  }, 2500);
}

window.addEventListener("beforeunload", () => {
  if (syncTimer) window.clearInterval(syncTimer);
  if (autoPreviewTimer) window.clearInterval(autoPreviewTimer);
});

void init();
