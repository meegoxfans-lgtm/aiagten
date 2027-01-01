/* RPI 完整交互组件：悬浮提交入口 + 进度条 + 审批卡片 + 刷新恢复。
   复用 system-events.js 的 SSE 连接，不另开 EventSource。 */
(function () {
  "use strict";

  var DRAWER_ID = "rpi-workbench-drawer";

  function ensureDrawer() {
    var drawer = document.getElementById(DRAWER_ID);
    if (!drawer) {
      drawer = document.createElement("div");
      drawer.id = DRAWER_ID;
      drawer.style.cssText = [
        "position:fixed",
        "right:20px",
        "bottom:20px",
        "width:460px",
        "max-width:calc(100vw - 32px)",
        "max-height:85vh",
        "overflow-y:auto",
        "z-index:9999",
        "display:flex",
        "flex-direction:column",
        "gap:12px",
        "font-family:system-ui,-apple-system,BlinkMacSystemFont,sans-serif",
      ].join(";");
      document.body.appendChild(drawer);
    }
    return drawer;
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // ─── 1. 悬浮快捷入口 ──────────────────────────────────────────────

  function mountLauncherButton() {
    if (document.getElementById("rpi-launcher-btn")) return;
    var btn = document.createElement("button");
    btn.id = "rpi-launcher-btn";
    btn.textContent = "\u26A1 新建 RPI 工程任务";
    btn.style.cssText = [
      "position:fixed",
      "right:20px",
      "top:16px",
      "z-index:9998",
      "padding:8px 14px",
      "background:#0f172a",
      "color:#fff",
      "border:none",
      "border-radius:8px",
      "font-size:13px",
      "font-weight:500",
      "cursor:pointer",
      "box-shadow:0 4px 12px rgba(15,23,42,0.18)",
    ].join(";");
    btn.addEventListener("click", openCreateCard);
    document.body.appendChild(btn);
  }

  function openCreateCard() {
    if (document.getElementById("rpi-create-card")) return;
    var drawer = ensureDrawer();
    var card = document.createElement("div");
    card.id = "rpi-create-card";
    card.style.cssText = [
      "background:#ffffff",
      "border:1px solid #cbd5e1",
      "border-left:4px solid #0f172a",
      "border-radius:10px",
      "box-shadow:0 12px 28px rgba(15,23,42,0.15)",
      "padding:14px 16px",
      "font-size:13px",
      "color:#1e293b",
    ].join(";");

    card.innerHTML =
      '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">' +
        '<strong style="color:#0f172a;">\u26A1 提交 RPI（研究 \u2192 规划 \u2192 实施）任务</strong>' +
        '<button type="button" class="btn-close" style="border:none;background:transparent;cursor:pointer;color:#64748b;font-size:16px;">\u2715</button>' +
      '</div>' +
      '<textarea class="rpi-goal-input" rows="3" placeholder="输入工程目标，例如：检查并重构日志模块，补充单元测试..." ' +
        'style="width:100%;box-sizing:border-box;padding:8px;border:1px solid #cbd5e1;border-radius:6px;font-size:12px;margin-bottom:10px;resize:vertical;"></textarea>' +
      '<div style="display:flex;justify-content:space-between;align-items:center;">' +
        '<label style="font-size:12px;color:#475569;display:flex;align-items:center;gap:4px;cursor:pointer;">' +
          '<input type="checkbox" class="rpi-auto-chk" /> 跳过人工审批直接实施' +
        '</label>' +
        '<button type="button" class="btn-submit" style="padding:6px 14px;background:#0f172a;color:#fff;border:none;border-radius:6px;cursor:pointer;font-weight:500;">' +
          '启动研究阶段' +
        '</button>' +
      '</div>';

    card.querySelector(".btn-close").addEventListener("click", function () { card.remove(); });
    card.querySelector(".btn-submit").addEventListener("click", async function () {
      var goal = card.querySelector(".rpi-goal-input").value.trim();
      var autoApprove = card.querySelector(".rpi-auto-chk").checked;
      if (!goal) return alert("请输入工程目标");

      var submitBtn = card.querySelector(".btn-submit");
      submitBtn.disabled = true;
      submitBtn.textContent = "正在提交...";

      try {
        var resp = await fetch("/api/tasks/rpi", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ goal: goal, auto_approve: autoApprove }),
        });
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        var data = await resp.json();
        card.remove();
        renderProgressBanner(data.task_id, goal, "已入队，正在执行阶段 1《研究调研》...");
      } catch (e) {
        alert("提交失败: " + e.message);
        submitBtn.disabled = false;
        submitBtn.textContent = "启动研究阶段";
      }
    });

    drawer.prepend(card);
  }

  // ─── 2. 轻量进度条 ────────────────────────────────────────────────

  function renderProgressBanner(taskId, title, stepMsg) {
    var drawer = ensureDrawer();
    var banner = document.getElementById("rpi-prog-" + taskId);
    if (!banner) {
      banner = document.createElement("div");
      banner.id = "rpi-prog-" + taskId;
      banner.style.cssText = [
        "background:#f8fafc",
        "border:1px solid #cbd5e1",
        "border-left:4px solid #0284c7",
        "border-radius:8px",
        "padding:10px 14px",
        "font-size:12px",
        "color:#334155",
        "box-shadow:0 4px 12px rgba(15,23,42,0.08)",
      ].join(";");
      drawer.appendChild(banner);
    }
    banner.innerHTML =
      '<div style="display:flex;justify-content:space-between;margin-bottom:4px;">' +
        '<strong style="color:#0369a1;">\u{1F504} RPI 任务执行中</strong>' +
        '<span style="font-family:monospace;color:#64748b;">' + escapeHtml(taskId) + '</span>' +
      '</div>' +
      (title ? '<div style="margin-bottom:4px;color:#0f172a;">' + escapeHtml(title) + '</div>' : "") +
      '<div class="rpi-step-msg" style="color:#475569;">' + escapeHtml(stepMsg) + '</div>';
  }

  function markProgressDone(taskId, status) {
    var prog = document.getElementById("rpi-prog-" + taskId);
    if (!prog) return;
    prog.style.borderLeftColor = status === "COMPLETED" ? "#16a34a" : "#dc2626";
    var msgEl = prog.querySelector(".rpi-step-msg");
    if (msgEl) {
      msgEl.textContent = status === "COMPLETED"
        ? "\u2705 实施与测试验证全部完成！"
        : "\u26A0\uFE0F 任务结束 (" + status + ")";
    }
    setTimeout(function () { prog.remove(); }, 6000);
  }

  // ─── 3. 核心审批卡片 ───────────────────────────────────────────────

  async function submitApproval(taskId, approved, modifiedPlan, cardEl) {
    var btns = cardEl.querySelectorAll("button");
    btns.forEach(function (b) { b.disabled = true; });

    try {
      var resp = await fetch("/api/tasks/" + encodeURIComponent(taskId) + "/approve", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          approved: approved,
          modified_plan: approved ? modifiedPlan : null,
        }),
      });
      if (!resp.ok) {
        var err = await resp.json().catch(function () { return {}; });
        throw new Error(err.detail || "HTTP " + resp.status);
      }
      cardEl.remove();
      if (approved) {
        renderProgressBanner(taskId, "", "[3/3 Implement] 计划已批准，Worker 正在执行代码修改与验证...");
      }
    } catch (e) {
      alert("提交审批失败: " + e.message);
      btns.forEach(function (b) { b.disabled = false; });
    }
  }

  function renderRpiApprovalCard(payload) {
    var taskId = payload.task_id;
    if (!taskId) return;

    // 移除同一任务的进度条，切换为审批卡片
    var oldProg = document.getElementById("rpi-prog-" + taskId);
    if (oldProg) oldProg.remove();

    if (document.getElementById("rpi-card-" + taskId)) return;

    var drawer = ensureDrawer();
    var card = document.createElement("div");
    card.id = "rpi-card-" + taskId;
    card.style.cssText = [
      "background:#ffffff",
      "border:1px solid #cbd5e1",
      "border-left:4px solid #2563eb",
      "border-radius:10px",
      "box-shadow:0 12px 28px rgba(15,23,42,0.14)",
      "padding:14px 16px",
      "color:#1e293b",
      "font-size:13px",
    ].join(";");

    card.innerHTML =
      '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">' +
        '<span style="font-weight:600;color:#1d4ed8;">\u{1F4CB} RPI 实施计划待审批</span>' +
        '<span style="font-size:11px;color:#64748b;font-family:monospace;">' + escapeHtml(taskId) + '</span>' +
      '</div>' +
      '<div style="margin-bottom:10px;color:#334155;line-height:1.4;">' +
        '<strong>工程目标：</strong>' + escapeHtml(payload.goal || "") +
      '</div>' +
      '<details open style="margin-bottom:10px;background:#f8fafc;padding:8px 10px;border-radius:6px;border:1px solid #e2e8f0;">' +
        '<summary style="cursor:pointer;font-weight:600;color:#334155;font-size:12px;">' +
          '\u{1F50D} 阶段 1《研究简报》（只读调研结论）' +
        '</summary>' +
        '<pre style="margin:6px 0 0;white-space:pre-wrap;font-size:12px;line-height:1.45;color:#475569;max-height:150px;overflow-y:auto;">' +
          escapeHtml(payload.research_doc || "暂无研究摘要") +
        '</pre>' +
      '</details>' +
      '<div style="margin-bottom:12px;">' +
        '<label style="display:block;font-weight:600;margin-bottom:4px;color:#0f172a;font-size:12px;">' +
          '\u270F\uFE0F 阶段 2《实施计划》（支持直接编辑微调后再批准）：' +
        '</label>' +
        '<textarea class="rpi-plan-editor" rows="7" style="width:100%;box-sizing:border-box;padding:8px;border:1px solid #94a3b8;border-radius:6px;font-size:12px;line-height:1.5;font-family:inherit;resize:vertical;">' +
          escapeHtml(payload.plan_doc || "") +
        '</textarea>' +
      '</div>' +
      '<div style="display:flex;justify-content:flex-end;gap:8px;">' +
        '<button type="button" class="btn-reject" style="padding:6px 12px;border:1px solid #cbd5e1;background:#fff;color:#475569;border-radius:6px;cursor:pointer;">' +
          '拒绝并取消' +
        '</button>' +
        '<button type="button" class="btn-approve" style="padding:6px 14px;border:none;background:#2563eb;color:#fff;font-weight:500;border-radius:6px;cursor:pointer;">' +
          '批准并继续实施' +
        '</button>' +
      '</div>';

    var editor = card.querySelector(".rpi-plan-editor");
    card.querySelector(".btn-approve").addEventListener("click", function () {
      submitApproval(taskId, true, editor.value, card);
    });
    card.querySelector(".btn-reject").addEventListener("click", function () {
      submitApproval(taskId, false, null, card);
    });

    drawer.appendChild(card);
  }

  // ─── 4. 防刷新丢单：页面加载时恢复 WAITING_APPROVAL 任务 ──────────

  async function restorePendingApprovals() {
    try {
      var resp = await fetch("/api/tasks?status=WAITING_APPROVAL&limit=50");
      if (!resp.ok) return;
      var data = await resp.json();
      var tasks = Array.isArray(data) ? data : (data.tasks || []);
      for (var i = 0; i < tasks.length; i++) {
        var t = tasks[i];
        if (t.kind !== "rpi:execute" || t.status !== "WAITING_APPROVAL") continue;
        var payload = typeof t.payload === "object" ? t.payload : {};
        var result = typeof t.result === "object" ? t.result : {};
        renderRpiApprovalCard({
          task_id: t.id,
          goal: payload.goal || "",
          research_doc: result.research_doc || "",
          plan_doc: result.plan_doc || "",
        });
      }
    } catch (e) {
      // 忽略首次拉取网络抖动
    }
  }

  // ─── 暴露全局钩子 ─────────────────────────────────────────────────

  window.renderRpiApprovalCard = renderRpiApprovalCard;
  window.renderRpiProgressBanner = renderProgressBanner;
  window.markRpiProgressDone = markProgressDone;

  // ─── DOMContentLoaded ─────────────────────────────────────────────

  window.addEventListener("DOMContentLoaded", function () {
    mountLauncherButton();
    restorePendingApprovals();
  });
})();
