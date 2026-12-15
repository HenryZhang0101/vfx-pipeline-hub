import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const PIPELINE_NODE_CLASSES = new Set([
    "VFXPipelineLoadMedia",
    "VFXPipelineSaveMedia",
    "VFXPipelineLoadAsset",
    "VFXPipelineSaveAsset",
]);

let currentContext = null;
let contextBadgeEl = null;

function showToast(summary, detail = "", severity = "info") {
    try {
        if (app.extensionManager?.toast?.add) {
            app.extensionManager.toast.add({
                severity,
                summary,
                detail,
                life: severity === "error" ? 6000 : 3500,
            });
            return;
        }
    } catch (_) {
        // fallback below
    }

    const toast = document.createElement("div");
    const borderCol = severity === "error" ? "#EB5757" : severity === "success" ? "#10b981" : "#2383E2";
    Object.assign(toast.style, {
        position: "fixed",
        bottom: "18px",
        right: "18px",
        zIndex: "99999",
        background: "#202020",
        color: "#E3E2E0",
        border: `1px solid ${borderCol}`,
        borderRadius: "6px",
        padding: "10px 14px",
        fontFamily: '"Segoe UI", Inter, -apple-system, sans-serif',
        fontSize: "12px",
        boxShadow: "0 6px 20px rgba(0,0,0,0.45)",
        maxWidth: "380px",
    });
    toast.innerHTML = `<div style="font-weight:600;margin-bottom:2px;">${escapeHtml(summary)}</div>` +
        (detail ? `<div style="color:#9B9A97;font-size:11px;word-break:break-word;">${escapeHtml(detail)}</div>` : "");
    document.body.appendChild(toast);
    setTimeout(() => toast.remove(), severity === "error" ? 5500 : 3200);
}

function escapeHtml(str) {
    return String(str ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
}

function findWidget(node, name) {
    return node?.widgets?.find((w) => w.name === name) || null;
}

function setComboOptions(widget, values, preferValue = null) {
    if (!widget) return;
    const opts = Array.isArray(values) && values.length > 0 ? values : [""];
    if (!widget.options) widget.options = {};
    widget.options.values = opts;
    const current = preferValue !== null && preferValue !== undefined ? preferValue : widget.value;
    if (opts.includes(current)) {
        widget.value = current;
    } else {
        widget.value = opts[0];
    }
}

async function fetchJson(url, options = undefined) {
    const resp = await api.fetchApi(url, options);
    return await resp.json();
}

function ensureContextBadge() {
    if (contextBadgeEl && document.body.contains(contextBadgeEl)) {
        return contextBadgeEl;
    }
    const badge = document.createElement("button");
    badge.id = "vfx-pipeline-context-badge";
    badge.title = "VFX Pipeline Shot Context — click to open Shot Workflow switcher";
    Object.assign(badge.style, {
        position: "fixed",
        bottom: "10px",
        left: "50%",
        transform: "translateX(-50%)",
        zIndex: "1000",
        background: "rgba(32, 32, 32, 0.92)",
        color: "#E3E2E0",
        border: "1px solid #2F2F2F",
        borderRadius: "999px",
        padding: "4px 12px",
        fontSize: "11px",
        fontFamily: '"Segoe UI", Inter, -apple-system, sans-serif',
        cursor: "pointer",
        display: "flex",
        alignItems: "center",
        gap: "7px",
        boxShadow: "0 2px 10px rgba(0,0,0,0.35)",
        backdropFilter: "blur(6px)",
    });
    badge.addEventListener("mouseenter", () => {
        badge.style.borderColor = "#10b981";
        badge.style.background = "#262626";
    });
    badge.addEventListener("mouseleave", () => {
        badge.style.borderColor = "#2F2F2F";
        badge.style.background = "rgba(32, 32, 32, 0.92)";
    });
    badge.addEventListener("click", () => openShotWorkflowModal());
    document.body.appendChild(badge);
    contextBadgeEl = badge;
    return badge;
}

function renderContextBadge(ctx) {
    currentContext = ctx || currentContext;
    const badge = ensureContextBadge();
    if (!currentContext || !currentContext.is_valid_project) {
        badge.innerHTML = `<span style="width:7px;height:7px;border-radius:50%;background:#9B9A97;display:inline-block;"></span>` +
            `<span style="color:#9B9A97;">VFX Pipeline: No Active Shot</span>`;
        return;
    }
    const parts = [currentContext.project_name || "Project"];
    if (currentContext.shot_id) parts.push(currentContext.shot_id);
    if (currentContext.task || currentContext.workflow_version) {
        parts.push([currentContext.task, currentContext.workflow_version].filter(Boolean).join(" "));
    }
    badge.innerHTML = `<span style="width:7px;height:7px;border-radius:50%;background:#10b981;display:inline-block;"></span>` +
        `<span style="font-weight:600;color:#E3E2E0;">VFX</span>` +
        `<span style="color:#9B9A97;">${escapeHtml(parts.join("  |  "))}</span>`;
}

// =========================================================================
// DYNAMIC NODE DROPDOWNS & PATH PREVIEW
// =========================================================================

async function refreshPipelineNode(node, changedField = "") {
    if (!node || !PIPELINE_NODE_CLASSES.has(node.comfyClass)) return;

    const isAsset = node.comfyClass === "VFXPipelineLoadAsset" || node.comfyClass === "VFXPipelineSaveAsset";
    const isSave = node.comfyClass === "VFXPipelineSaveMedia" || node.comfyClass === "VFXPipelineSaveAsset";
    const category = isAsset ? "assets" : "media";

    const wProj = findWidget(node, "project_root");
    const wShot = findWidget(node, "shot_id");
    const wIdent = findWidget(node, "identifier");
    const wVer = findWidget(node, "version");
    const wFile = findWidget(node, "filename");

    const params = new URLSearchParams({
        project_root: wProj?.value || "",
        shot_id: wShot?.value || "",
        category,
        identifier: (!isSave && wIdent?.value) ? wIdent.value : "",
        version: (!isSave && wVer?.value) ? wVer.value : "latest",
    });

    try {
        const data = await fetchJson(`/vfx_pipeline/media_options?${params.toString()}`);
        if (!data?.ok) return;

        setComboOptions(wProj, data.projects, wProj?.value || data.active?.project_root);
        setComboOptions(
            wShot,
            data.shots,
            changedField === "project_root" ? data.active?.shot_id : (wShot?.value || data.active?.shot_id)
        );

        if (!isSave) {
            setComboOptions(
                wIdent,
                data.identifiers,
                (changedField === "project_root" || changedField === "shot_id")
                    ? data.active?.identifier
                    : (wIdent?.value || data.active?.identifier)
            );
            setComboOptions(
                wVer,
                data.versions,
                (changedField === "project_root" || changedField === "shot_id" || changedField === "identifier")
                    ? "latest"
                    : (wVer?.value || "latest")
            );
            if (isAsset && wFile) {
                setComboOptions(wFile, data.files, changedField ? "auto (first file)" : wFile.value);
            }
            const info = data.resolved_info || {};
            node._vfxResolvedFolder = info.folder_path || "";
            if (node._vfxStatusWidget) {
                node._vfxStatusWidget.value = info.display_file
                    ? `${info.version}: ${info.display_file} (${info.range_display || ""})`
                    : "(no media found)";
            }
        } else {
            // Optionally sync shot start_frame / fps when user switches shot on Save Media
            if (changedField === "shot_id" && data.shot_specs) {
                const wSf = findWidget(node, "start_frame");
                const wFps = findWidget(node, "fps");
                if (wSf && data.shot_specs.start_frame) wSf.value = data.shot_specs.start_frame;
                if (wFps && data.shot_specs.fps) wFps.value = data.shot_specs.fps;
            }
            await refreshSaveNodePreview(node);
        }

        app.graph?.setDirtyCanvas(true, true);
    } catch (err) {
        console.warn("[VFX Pipeline] Failed refreshing node options:", err);
    }
}

async function refreshSaveNodePreview(node) {
    if (!node) return;
    const isAsset = node.comfyClass === "VFXPipelineSaveAsset";
    const payload = {
        project_root: findWidget(node, "project_root")?.value || "",
        shot_id: findWidget(node, "shot_id")?.value || "",
        category: isAsset ? "assets" : "media",
        identifier: findWidget(node, "identifier")?.value || (isAsset ? "ai_asset" : "ai"),
        version_mode: findWidget(node, "version_mode")?.value || "Auto Next",
        manual_version: findWidget(node, "manual_version")?.value || 1,
        file_format: findWidget(node, "file_format")?.value || "PNG (8-bit)",
        single_frame_naming: findWidget(node, "single_frame_naming")?.value || "Frame Numbered",
        start_frame: findWidget(node, "start_frame")?.value || 1001,
    };
    try {
        const res = await fetchJson("/vfx_pipeline/resolve_save_path", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        if (res?.ok) {
            node._vfxResolvedFolder = res.out_dir || "";
            if (node._vfxStatusWidget) {
                const tail = (res.output_pattern || "").split("/").slice(-3).join("/");
                node._vfxStatusWidget.value = `${res.resolved_version} -> ${tail}`;
            }
        } else if (node._vfxStatusWidget) {
            node._vfxStatusWidget.value = res?.error || "(invalid project/shot)";
        }
        app.graph?.setDirtyCanvas(true, true);
    } catch (_) {
        // ignore transient errors
    }
}

function attachPipelineNodeBehaviors(node) {
    if (!node || !PIPELINE_NODE_CLASSES.has(node.comfyClass) || node._vfxWired) {
        return;
    }
    node._vfxWired = true;

    const isSave = node.comfyClass === "VFXPipelineSaveMedia" || node.comfyClass === "VFXPipelineSaveAsset";
    const cascadeNames = isSave
        ? ["project_root", "shot_id"]
        : ["project_root", "shot_id", "identifier", "version"];

    for (const wName of cascadeNames) {
        const w = findWidget(node, wName);
        if (!w) continue;
        const origCb = w.callback;
        w.callback = function (...args) {
            const ret = origCb ? origCb.apply(this, args) : undefined;
            refreshPipelineNode(node, wName);
            return ret;
        };
    }

    if (isSave) {
        for (const wName of ["identifier", "version_mode", "manual_version", "file_format", "single_frame_naming", "start_frame"]) {
            const w = findWidget(node, wName);
            if (!w) continue;
            const origCb = w.callback;
            w.callback = function (...args) {
                const ret = origCb ? origCb.apply(this, args) : undefined;
                refreshSaveNodePreview(node);
                return ret;
            };
        }
    }

    // Add read-only resolved status line + action buttons (non-serialized UI widgets)
    const statusWidget = node.addWidget("text", "resolved", "(click Refresh)", () => {}, { serialize: false });
    statusWidget.serialize = false;
    statusWidget.disabled = true;
    node._vfxStatusWidget = statusWidget;

    const refreshBtn = node.addWidget("button", "↻ Refresh Pipeline", null, () => {
        refreshPipelineNode(node, "");
    });
    refreshBtn.serialize = false;

    const openBtn = node.addWidget("button", "📂 Open Folder", null, async () => {
        const target = node._vfxResolvedFolder || findWidget(node, "project_root")?.value || "";
        const res = await fetchJson("/vfx_pipeline/open_folder", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ path: target }),
        });
        if (!res?.ok) {
            showToast("Open Folder", res?.error || "Folder not created yet.", "error");
        }
    });
    openBtn.serialize = false;

    // Populate live disk values shortly after node creation/deserialization
    setTimeout(() => refreshPipelineNode(node, ""), 150);
}

function refreshAllPipelineNodes() {
    const nodes = app.graph?._nodes || [];
    let count = 0;
    for (const n of nodes) {
        if (PIPELINE_NODE_CLASSES.has(n.comfyClass)) {
            refreshPipelineNode(n, "");
            count += 1;
        }
    }
    showToast("VFX Pipeline", `Refreshed ${count} VFX Pipeline node(s).`, "info");
}

// =========================================================================
// WORKFLOW SAVE / VERSION-UP / LOAD ACTIONS
// =========================================================================

async function saveWorkflowToShot() {
    const graphData = app.graph?.serialize();
    if (!graphData) {
        showToast("Save Workflow", "No active graph to save.", "error");
        return;
    }
    const res = await fetchJson("/vfx_pipeline/save_workflow", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
            workflow: graphData,
            workflow_path: currentContext?.workflow_path || "",
            project_root: currentContext?.vfx_root || "",
            shot_id: currentContext?.shot_id || "",
            task: currentContext?.task || "ai",
        }),
    });
    if (res?.ok) {
        renderContextBadge(res.context);
        showToast("Saved Workflow to Shot", res.filename || res.workflow_path, "success");
    } else {
        showToast("Save Failed", res?.error || "Could not save workflow.", "error");
    }
}

async function versionUpWorkflow() {
    const graphData = app.graph?.serialize();
    if (!graphData) {
        showToast("Version Up", "No active graph.", "error");
        return;
    }
    const comment = window.prompt("Optional version-up comment:", "") ?? "";
    const res = await fetchJson("/vfx_pipeline/version_up_workflow", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
            workflow: graphData,
            project_root: currentContext?.vfx_root || "",
            shot_id: currentContext?.shot_id || "",
            task: currentContext?.task || "ai",
            comment,
        }),
    });
    if (res?.ok) {
        renderContextBadge(res.context);
        // Update Save node path previews so Match Workflow reflects the new v####
        for (const n of app.graph?._nodes || []) {
            if (n.comfyClass === "VFXPipelineSaveMedia" || n.comfyClass === "VFXPipelineSaveAsset") {
                refreshSaveNodePreview(n);
            }
        }
        showToast("Versioned Up Workflow", `${res.filename} (${res.version})`, "success");
    } else {
        showToast("Version Up Failed", res?.error || "Could not version up workflow.", "error");
    }
}

async function openShotFolder() {
    const res = await fetchJson("/vfx_pipeline/open_folder", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: "" }),
    });
    if (!res?.ok) {
        showToast("Open Shot Folder", res?.error || "No active shot folder.", "error");
    }
}

async function applyIncomingWorkflow(payload) {
    if (!payload?.workflow) return;
    try {
        await app.loadGraphData(payload.workflow);
        if (payload.context) {
            renderContextBadge(payload.context);
        }
        showToast(
            "VFX Pipeline Workflow Loaded",
            payload.filename || payload.workflow_path || "",
            "success"
        );
    } catch (err) {
        console.error("[VFX Pipeline] Failed calling app.loadGraphData:", err);
        showToast("Load Workflow Error", String(err), "error");
    }
}

async function openShotWorkflowModal() {
    const existing = document.getElementById("vfx-pipeline-workflow-modal");
    if (existing) existing.remove();

    const overlay = document.createElement("div");
    overlay.id = "vfx-pipeline-workflow-modal";
    Object.assign(overlay.style, {
        position: "fixed",
        inset: "0",
        zIndex: "100000",
        background: "rgba(0,0,0,0.65)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        fontFamily: '"Segoe UI", Inter, -apple-system, sans-serif',
    });

    const card = document.createElement("div");
    Object.assign(card.style, {
        width: "640px",
        maxWidth: "92vw",
        maxHeight: "80vh",
        background: "#191919",
        color: "#E3E2E0",
        border: "1px solid #2F2F2F",
        borderRadius: "8px",
        padding: "16px",
        display: "flex",
        flexDirection: "column",
        gap: "10px",
        boxShadow: "0 12px 40px rgba(0,0,0,0.6)",
    });

    card.innerHTML = `
        <div style="display:flex;align-items:center;justify-content:space-between;">
            <div style="font-size:14px;font-weight:600;">VFX Pipeline — Open Shot Workflow</div>
            <button id="vfx-modal-close" style="background:#262626;color:#E3E2E0;border:1px solid #2F2F2F;border-radius:4px;padding:4px 10px;cursor:pointer;">Close</button>
        </div>
        <div style="display:flex;gap:8px;">
            <select id="vfx-modal-project" style="flex:2;background:#202020;color:#E3E2E0;border:1px solid #2F2F2F;border-radius:4px;padding:6px;font-size:12px;"></select>
            <select id="vfx-modal-shot" style="flex:1;background:#202020;color:#E3E2E0;border:1px solid #2F2F2F;border-radius:4px;padding:6px;font-size:12px;"></select>
        </div>
        <div id="vfx-modal-list" style="flex:1;overflow-y:auto;border:1px solid #2F2F2F;border-radius:6px;background:#202020;min-height:220px;padding:6px;"></div>
    `;
    overlay.appendChild(card);
    document.body.appendChild(overlay);

    overlay.addEventListener("click", (e) => {
        if (e.target === overlay) overlay.remove();
    });
    card.querySelector("#vfx-modal-close").addEventListener("click", () => overlay.remove());

    const projSel = card.querySelector("#vfx-modal-project");
    const shotSel = card.querySelector("#vfx-modal-shot");
    const listDiv = card.querySelector("#vfx-modal-list");

    async function loadList(proj = "", shot = "") {
        const q = new URLSearchParams({ project_root: proj, shot_id: shot });
        const data = await fetchJson(`/vfx_pipeline/list_workflows?${q.toString()}`);
        if (!data?.ok) return;

        projSel.innerHTML = (data.projects || []).map(
            (p) => `<option value="${escapeHtml(p)}" ${p === data.active_project ? "selected" : ""}>${escapeHtml(p)}</option>`
        ).join("");
        shotSel.innerHTML = (data.shots || []).map(
            (s) => `<option value="${escapeHtml(s)}" ${s === data.active_shot ? "selected" : ""}>${escapeHtml(s)}</option>`
        ).join("");

        const wfs = data.workflows || [];
        if (wfs.length === 0) {
            listDiv.innerHTML = `<div style="color:#9B9A97;padding:24px;text-align:center;font-size:12px;">No ComfyUI (.json) workflows in this shot yet.<br/>Create one from DCC Launcher or click Save Workflow to Shot.</div>`;
            return;
        }
        listDiv.innerHTML = "";
        for (const wf of wfs) {
            const row = document.createElement("div");
            Object.assign(row.style, {
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                padding: "8px 10px",
                borderRadius: "5px",
                cursor: "pointer",
                marginBottom: "4px",
                background: "#262626",
                border: "1px solid #2F2F2F",
            });
            row.innerHTML = `
                <div>
                    <div style="font-size:12px;font-weight:600;color:#E3E2E0;">${escapeHtml(wf.task)} / ${escapeHtml(wf.version)} — ${escapeHtml(wf.filename)}</div>
                    <div style="font-size:11px;color:#9B9A97;">${escapeHtml(wf.comment || "No comment")} • ${escapeHtml(wf.user)} • ${escapeHtml(wf.mtime_str)}</div>
                </div>
                <span style="color:#10b981;font-size:11px;font-weight:600;">Open</span>
            `;
            row.addEventListener("mouseenter", () => (row.style.borderColor = "#10b981"));
            row.addEventListener("mouseleave", () => (row.style.borderColor = "#2F2F2F"));
            row.addEventListener("click", async () => {
                const loadRes = await fetchJson("/vfx_pipeline/load_workflow", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ workflow_path: wf.filepath }),
                });
                if (!loadRes?.ok) {
                    showToast("Open Workflow", loadRes?.error || "Failed to open workflow.", "error");
                }
                overlay.remove();
            });
            listDiv.appendChild(row);
        }
    }

    projSel.addEventListener("change", () => loadList(projSel.value, ""));
    shotSel.addEventListener("change", () => loadList(projSel.value, shotSel.value));
    await loadList(currentContext?.vfx_root || "", currentContext?.shot_id || "");
}

// =========================================================================
// EXTENSION REGISTRATION
// =========================================================================

app.registerExtension({
    name: "VFXPipelineHub.ComfyExtension",

    commands: [
        {
            id: "vfx-pipeline.save-workflow",
            label: "Save Workflow to Shot",
            icon: "pi pi-save",
            function: () => saveWorkflowToShot(),
        },
        {
            id: "vfx-pipeline.version-up",
            label: "Save As New Version (+v)",
            icon: "pi pi-plus-circle",
            function: () => versionUpWorkflow(),
        },
        {
            id: "vfx-pipeline.open-workflow",
            label: "Open Shot Workflow...",
            icon: "pi pi-folder-open",
            function: () => openShotWorkflowModal(),
        },
        {
            id: "vfx-pipeline.open-shot-folder",
            label: "Open Shot Folder",
            icon: "pi pi-external-link",
            function: () => openShotFolder(),
        },
        {
            id: "vfx-pipeline.refresh-nodes",
            label: "Refresh All Pipeline Nodes",
            icon: "pi pi-refresh",
            function: () => refreshAllPipelineNodes(),
        },
    ],

    menuCommands: [
        {
            path: ["VFX Pipeline"],
            commands: [
                "vfx-pipeline.save-workflow",
                "vfx-pipeline.version-up",
                "vfx-pipeline.open-workflow",
                "vfx-pipeline.open-shot-folder",
                "vfx-pipeline.refresh-nodes",
            ],
        },
    ],

    keybindings: [
        {
            combo: { key: "s", ctrl: true, shift: true },
            commandId: "vfx-pipeline.save-workflow",
        },
    ],

    async setup() {
        api.addEventListener("vfx_pipeline.load_workflow", async (event) => {
            await applyIncomingWorkflow(event.detail);
        });

        try {
            const ctxData = await fetchJson("/vfx_pipeline/context");
            if (ctxData?.ok) {
                renderContextBadge(ctxData.context);
            }
        } catch (err) {
            console.warn("[VFX Pipeline] Context fetch failed:", err);
        }

        // Check for a startup workflow queued when ComfyUI was launched from DCC Launcher
        try {
            const pending = await fetchJson("/vfx_pipeline/pending_workflow");
            if (pending?.ok && pending.has_pending && pending.workflow) {
                setTimeout(() => applyIncomingWorkflow(pending), 350);
            }
        } catch (err) {
            console.warn("[VFX Pipeline] Pending workflow check failed:", err);
        }
    },

    async nodeCreated(node) {
        attachPipelineNodeBehaviors(node);
    },

    async afterConfigureGraph() {
        // Sync active context whenever a workflow carrying extra.vfx_pipeline is loaded/dropped
        const meta = app.graph?.extra?.vfx_pipeline;
        if (meta && typeof meta === "object") {
            try {
                const res = await fetchJson("/vfx_pipeline/set_context", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(meta),
                });
                if (res?.ok) {
                    renderContextBadge(res.context);
                }
            } catch (_) {
                // ignore
            }
        }
        for (const n of app.graph?._nodes || []) {
            attachPipelineNodeBehaviors(n);
        }
    },
});
