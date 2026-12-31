//! Codex Desktop SuperAgent 会话内联渲染的 MCP Apps 交互式 HTML 卡片模板。
//!
//! 设计要点：
//! - 纯内联 HTML/CSS/JS，零外部 CDN 依赖，离线瞬开并同时兼容浅色与深色主题；
//! - 双桥接通信：优先走标准 MCP Apps `postMessage` JSON-RPC 2.0（`ui/initialize`、`tools/call`、`ui/open-link`、
//!   `ui/notifications/size-changed`），并在存在 `window.openai` 时自动回退兼容；
//! - 所有卡片按钮回调直接命中本地 `codex-router-cli mcp` -> `~/.codex/router/daemon.sock` -> `Codex Router.app` Daemon，
//!   结果原地更新为回执，不产生多余的 SuperAgent 对话回合。

/// 高优主题 / 待办 / 告警操作卡片的资源 URI。
pub const ACTION_CARD_URI: &str = "ui://codex-router/action-card.html";
/// MCP Apps HTML 资源的标准 MIME Type。
pub const MCP_APP_MIME_TYPE: &str = "text/html;profile=mcp-app";

/// 高优主题 / 待办 / 告警统一操作卡片完整 HTML。
pub const ACTION_CARD_HTML: &str = r##"<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Codex Router 操作卡片</title>
<style>
:root {
  --bg: #ffffff;
  --bg-subtle: #f6f7f9;
  --border: #e3e6ec;
  --text: #14171f;
  --text-sec: #4b5565;
  --text-muted: #768091;
  --accent: #2563eb;
  --accent-hover: #1d4ed8;
  --ok-bg: #ecfdf3;
  --ok-border: #a6f4c5;
  --ok-text: #067647;
  --amber-bg: #fffbeb;
  --amber-border: #fde68a;
  --amber-text: #b45309;
  --red-bg: #fef2f2;
  --red-border: #fecaca;
  --red-text: #b91c1c;
  --purple-bg: #f5f3ff;
  --purple-border: #ddd6fe;
  --purple-text: #6d28d9;
  --radius: 12px;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: #181a20;
    --bg-subtle: #20232b;
    --border: #2e3340;
    --text: #f3f4f6;
    --text-sec: #cbd5e1;
    --text-muted: #94a3b8;
    --accent: #3b82f6;
    --accent-hover: #2563eb;
    --ok-bg: rgba(16,185,129,0.14);
    --ok-border: rgba(16,185,129,0.35);
    --ok-text: #6ee7b7;
    --amber-bg: rgba(245,158,11,0.14);
    --amber-border: rgba(245,158,11,0.35);
    --amber-text: #fcd34d;
    --red-bg: rgba(239,68,68,0.14);
    --red-border: rgba(239,68,68,0.35);
    --red-text: #fca5a5;
    --purple-bg: rgba(139,92,246,0.16);
    --purple-border: rgba(139,92,246,0.35);
    --purple-text: #c4b5fd;
  }
}
[data-theme="dark"] {
  --bg: #181a20;
  --bg-subtle: #20232b;
  --border: #2e3340;
  --text: #f3f4f6;
  --text-sec: #cbd5e1;
  --text-muted: #94a3b8;
  --accent: #3b82f6;
  --accent-hover: #2563eb;
  --ok-bg: rgba(16,185,129,0.14);
  --ok-border: rgba(16,185,129,0.35);
  --ok-text: #6ee7b7;
  --amber-bg: rgba(245,158,11,0.14);
  --amber-border: rgba(245,158,11,0.35);
  --amber-text: #fcd34d;
  --red-bg: rgba(239,68,68,0.14);
  --red-border: rgba(239,68,68,0.35);
  --red-text: #fca5a5;
  --purple-bg: rgba(139,92,246,0.16);
  --purple-border: rgba(139,92,246,0.35);
  --purple-text: #c4b5fd;
}
* { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 0;
  background: transparent;
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Helvetica Neue", sans-serif;
  font-size: 13px;
  line-height: 1.5;
}
.card {
  background: var(--bg);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
.header-left { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.title { font-size: 14px; font-weight: 600; }
.section-title { font-size: 12px; font-weight: 600; color: var(--text-muted); margin-bottom: 6px; }
.list { display: flex; flex-direction: column; gap: 8px; }
.row {
  background: var(--bg-subtle);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 10px 12px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.row.tier-red { border-left: 3px solid var(--red-text); }
.row.tier-amber { border-left: 3px solid var(--amber-text); }
.row-top {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.row-title { font-weight: 600; color: var(--text); word-break: break-word; }
.row-sub { font-size: 12px; color: var(--text-sec); word-break: break-word; }
.row-muted { font-size: 11.5px; color: var(--text-muted); word-break: break-word; }
.actions { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.pill {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 500;
  background: var(--bg);
  border: 1px solid var(--border);
  color: var(--text-sec);
  white-space: nowrap;
}
.pill-red { background: var(--red-bg); border-color: var(--red-border); color: var(--red-text); }
.pill-amber { background: var(--amber-bg); border-color: var(--amber-border); color: var(--amber-text); }
.pill-purple { background: var(--purple-bg); border-color: var(--purple-border); color: var(--purple-text); }
.pill-ok { background: var(--ok-bg); border-color: var(--ok-border); color: var(--ok-text); }
.btn {
  appearance: none;
  border: 1px solid var(--border);
  background: var(--bg);
  color: var(--text);
  border-radius: 7px;
  padding: 3px 9px;
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
}
.btn:hover:not(:disabled) { opacity: 0.86; }
.btn:disabled { opacity: 0.5; cursor: not-allowed; }
.btn-primary { background: var(--accent); border-color: var(--accent); color: #fff; }
.btn-ghost { border-color: transparent; background: transparent; color: var(--text-sec); }
.receipt {
  font-size: 12px;
  color: var(--ok-text);
  background: var(--ok-bg);
  border: 1px solid var(--ok-border);
  border-radius: 8px;
  padding: 5px 9px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.err {
  font-size: 12px;
  color: var(--red-text);
  background: var(--red-bg);
  border: 1px solid var(--red-border);
  border-radius: 8px;
  padding: 6px 9px;
}
.empty { color: var(--text-muted); font-size: 12.5px; padding: 8px 0; }
</style>
</head>
<body>
<div id="root"><div class="card"><div class="empty">正在载入操作卡片…</div></div></div>
<script>
(function() {
  let rpcSeq = 1;
  const pending = new Map();
  const state = {
    data: null,
    rowStatus: {},
    rowBusy: {},
    rowError: {}
  };

  function postMessageRaw(msg) {
    try { window.parent.postMessage(msg, "*"); } catch (_) {}
  }
  function postRequest(method, params) {
    return new Promise((resolve, reject) => {
      const id = rpcSeq++;
      const timer = setTimeout(() => {
        pending.delete(id);
        reject(new Error("等待宿主响应超时：" + method));
      }, 90000);
      pending.set(id, { resolve, reject, timer });
      postMessageRaw({ jsonrpc: "2.0", id, method, params });
    });
  }
  function notifySize() {
    const h = Math.ceil(document.documentElement.scrollHeight || document.body.scrollHeight || 0);
    const w = Math.ceil(document.documentElement.scrollWidth || document.body.scrollWidth || 0);
    if (h > 0) {
      postMessageRaw({ jsonrpc: "2.0", method: "ui/notifications/size-changed", params: { width: w, height: h } });
      if (window.openai && typeof window.openai.notifyIntrinsicHeight === "function") {
        try { window.openai.notifyIntrinsicHeight(h); } catch (_) {}
      }
    }
  }
  function extractToolPayload(res) {
    if (!res) return {};
    if (res.isError) {
      const txt = (res.content && res.content[0] && res.content[0].text) || "执行失败";
      throw new Error(txt);
    }
    if (res.structuredContent) return res.structuredContent;
    if (res.content && res.content[0] && res.content[0].text) {
      try { return JSON.parse(res.content[0].text); } catch (_) { return { message: res.content[0].text }; }
    }
    return res;
  }
  async function callAppTool(name, args) {
    if (window.openai && typeof window.openai.callTool === "function") {
      return extractToolPayload(await window.openai.callTool(name, args));
    }
    return extractToolPayload(await postRequest("tools/call", { name, arguments: args }));
  }
  async function openExternalLink(url) {
    if (!url) return;
    if (window.openai && typeof window.openai.openExternal === "function") {
      try { await window.openai.openExternal({ href: url }); return; } catch (_) {}
    }
    try { await postRequest("ui/open-link", { url }); return; } catch (_) {}
    try { window.open(url, "_blank"); } catch (_) {}
  }
  function applyHostTheme(ctx) {
    if (!ctx) return;
    const t = ctx.theme || ctx.colorScheme;
    if (t === "dark" || t === "light") document.documentElement.setAttribute("data-theme", t);
  }
  function esc(s) {
    return String(s || "").replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
  }

  function kindBadge(kind) {
    switch (kind) {
      case "waiting_approval": return ["等审批", "pill-red"];
      case "waiting_user_input": return ["等输入", "pill-red"];
      case "anomaly": return ["异常", "pill-red"];
      case "awaiting_user":
      case "read_idle": return ["待拍板", "pill-amber"];
      case "deep_todo": return ["待办", "pill-amber"];
      case "focus_fadeout": return ["淡出建议", "pill-purple"];
      default: return ["待处理", "pill-amber"];
    }
  }

  function renderRowReceipt(key) {
    const rec = state.rowStatus[key];
    if (!rec) return "";
    let html = '<div class="receipt"><span>✅ ' + esc(rec.message) + '</span>';
    if (rec.deep_link) {
      html += '<button class="btn" data-open-link="' + esc(rec.deep_link) + '">打开目标会话 ↗</button>';
    }
    html += '</div>';
    return html;
  }

  function render() {
    const root = document.getElementById("root");
    const d = state.data;
    if (!d) return;

    let html = '<div class="card">';
    html += '<div class="header"><div class="header-left">';
    if (d.view === "alerts") {
      const cnt = d.summary_counts || {};
      html += '<span class="title">待我处理告警与待办</span>';
      if (cnt.red > 0) html += '<span class="pill pill-red">' + cnt.red + ' 项阻塞/异常</span>';
      if (cnt.amber > 0) html += '<span class="pill pill-amber">' + cnt.amber + ' 项待拍板/待办</span>';
      if (cnt.deferred > 0) html += '<span class="pill">已暂缓 ' + cnt.deferred + '</span>';
    } else if (d.view === "priorities") {
      html += '<span class="title">高优主题与待办</span>';
      html += '<span class="pill pill-purple">' + ((d.focuses || []).length) + ' 个主题</span>';
      html += '<span class="pill pill-amber">' + ((d.todos || []).length) + ' 项待办</span>';
    } else {
      html += '<span class="title">操作已完成</span>';
    }
    html += '</div><button class="btn btn-ghost" id="btn-open-app">在 Codex Router 打开 ↗</button></div>';

    if (d.view === "priorities") {
      const focuses = d.focuses || [];
      const todos = d.todos || [];
      if (focuses.length > 0) {
        html += '<div><div class="section-title">活跃高优主题</div><div class="list">';
        for (const f of focuses) {
          const key = "focus:" + f.focus_id;
          const busy = !!state.rowBusy[key];
          const done = !!state.rowStatus[key];
          html += '<div class="row"><div class="row-top"><div>';
          html += '<span class="pill pill-purple" style="margin-right:6px;">★ 高优</span>';
          html += '<span class="row-title">' + esc(f.name) + '</span>';
          html += ' <span class="pill">' + (f.matched_session_count || 0) + ' 会话 · ' + (f.open_todo_count || 0) + ' 待办</span>';
          if (f.fadeout_candidate) html += ' <span class="pill pill-amber">建议淡出</span>';
          html += '</div>';
          if (!done) {
            html += '<div class="actions">';
            html += '<button class="btn" data-focus-action="keep_high" data-focus-id="' + esc(f.focus_id) + '" ' + (busy ? 'disabled' : '') + '>保持高优</button>';
            html += '<button class="btn" data-focus-action="downgrade" data-focus-id="' + esc(f.focus_id) + '" ' + (busy ? 'disabled' : '') + '>淡出</button>';
            html += '</div>';
          }
          html += '</div>';
          if (f.description) html += '<div class="row-sub">' + esc(f.description) + '</div>';
          if (state.rowError[key]) html += '<div class="err">' + esc(state.rowError[key]) + '</div>';
          html += renderRowReceipt(key) + '</div>';
        }
        html += '</div></div>';
      }

      html += '<div><div class="section-title">高优待办 TODO</div>';
      if (todos.length === 0) {
        html += '<div class="empty">当前暂无待处理高优 TODO。</div>';
      } else {
        html += '<div class="list">';
        for (const t of todos) {
          const key = "todo:" + t.todo_id;
          const busy = !!state.rowBusy[key];
          const done = !!state.rowStatus[key];
          html += '<div class="row tier-amber"><div class="row-top"><div style="min-width:0;">';
          html += '<div class="row-muted">';
          html += '<span class="pill pill-amber" style="margin-right:6px;">待办</span>';
          html += esc(t.source_session_title || t.source_project_name || "关联会话") + ' · ' + esc(t.host_name || t.host_id);
          if (t.source_is_running) html += ' · <span class="pill pill-ok">运行中</span>';
          html += '</div>';
          html += '<div class="row-title" style="margin-top:3px;">' + esc(t.title) + '</div>';
          if (t.source_brief_state) html += '<div class="row-muted">前情：' + esc(t.source_brief_state) + '</div>';
          html += '</div>';
          if (!done) {
            html += '<div class="actions">';
            html += '<button class="btn" data-todo-action="todo_done" data-todo-id="' + esc(t.todo_id) + '" ' + (busy ? 'disabled' : '') + '>完成</button>';
            html += '<button class="btn" data-todo-action="todo_snooze" data-todo-id="' + esc(t.todo_id) + '" ' + (busy ? 'disabled' : '') + '>暂缓</button>';
            html += '<button class="btn" data-todo-action="todo_dismiss" data-todo-id="' + esc(t.todo_id) + '" ' + (busy ? 'disabled' : '') + '>忽略</button>';
            if (t.source_deep_link) html += '<button class="btn" data-open-link="' + esc(t.source_deep_link) + '">打开 ↗</button>';
            html += '</div>';
          }
          html += '</div>';
          if (state.rowError[key]) html += '<div class="err">' + esc(state.rowError[key]) + '</div>';
          html += renderRowReceipt(key) + '</div>';
        }
        html += '</div>';
      }
      html += '</div>';
    } else if (d.view === "alerts") {
      const items = d.items || [];
      if (items.length === 0) {
        html += '<div class="empty">当前没有需要你介入的阻塞或待办项，全部会话运转平稳。</div>';
      } else {
        html += '<div class="list">';
        for (const a of items) {
          const key = "alert:" + a.id;
          const busy = !!state.rowBusy[key];
          const done = !!state.rowStatus[key];
          const [badgeText, badgeCls] = kindBadge(a.kind);
          html += '<div class="row ' + (a.tier === 'red' ? 'tier-red' : 'tier-amber') + '">';
          html += '<div class="row-top"><div style="min-width:0;">';
          html += '<div class="row-muted">';
          html += '<span class="pill ' + badgeCls + '" style="margin-right:6px;">' + esc(badgeText) + '</span>';
          html += esc(a.project_name || "") + ' · ' + esc(a.host_name || a.host_id);
          html += '</div>';
          html += '<div class="row-title" style="margin-top:3px;">' + esc(a.title) + '</div>';
          if (a.summary) html += '<div class="row-sub">' + esc(a.summary) + '</div>';
          if (a.source_context && a.source_context !== a.summary) html += '<div class="row-muted">前情：' + esc(a.source_context) + '</div>';
          html += '</div>';
          if (!done) {
            html += '<div class="actions">';
            if (a.kind === "deep_todo" && a.todo_id) {
              html += '<button class="btn" data-alert-todo="todo_done" data-key="' + esc(key) + '" data-todo-id="' + esc(a.todo_id) + '" ' + (busy ? 'disabled' : '') + '>完成</button>';
              html += '<button class="btn" data-alert-todo="todo_snooze" data-key="' + esc(key) + '" data-todo-id="' + esc(a.todo_id) + '" ' + (busy ? 'disabled' : '') + '>暂缓</button>';
            } else if (a.kind === "focus_fadeout" && a.focus_id) {
              html += '<button class="btn btn-primary" data-alert-focus="keep_high" data-key="' + esc(key) + '" data-focus-id="' + esc(a.focus_id) + '" ' + (busy ? 'disabled' : '') + '>保持高优</button>';
              html += '<button class="btn" data-alert-focus="downgrade" data-key="' + esc(key) + '" data-focus-id="' + esc(a.focus_id) + '" ' + (busy ? 'disabled' : '') + '>确认淡出</button>';
            } else {
              if (a.can_retry) {
                html += '<button class="btn btn-primary" data-alert-action="retry" data-key="' + esc(key) + '" data-host-id="' + esc(a.host_id) + '" data-thread-id="' + esc(a.thread_id || "") + '" ' + (busy ? 'disabled' : '') + '>重试</button>';
                html += '<button class="btn" data-alert-action="compact_retry" data-key="' + esc(key) + '" data-host-id="' + esc(a.host_id) + '" data-thread-id="' + esc(a.thread_id || "") + '" ' + (busy ? 'disabled' : '') + '>压缩续跑</button>';
              }
              if (a.can_mark_done) {
                html += '<button class="btn btn-primary" data-alert-action="mark_done" data-key="' + esc(key) + '" data-host-id="' + esc(a.host_id) + '" data-thread-id="' + esc(a.thread_id || "") + '" ' + (busy ? 'disabled' : '') + '>已处理</button>';
              }
              if (a.can_defer) {
                html += '<button class="btn" data-alert-action="defer" data-key="' + esc(key) + '" data-host-id="' + esc(a.host_id) + '" data-thread-id="' + esc(a.thread_id || "") + '" ' + (busy ? 'disabled' : '') + '>暂缓 24h</button>';
              }
              if (a.thread_id) {
                html += '<button class="btn" data-alert-action="mute" data-key="' + esc(key) + '" data-host-id="' + esc(a.host_id) + '" data-thread-id="' + esc(a.thread_id) + '" ' + (busy ? 'disabled' : '') + '>静音 4h</button>';
              }
            }
            if (a.deep_link) html += '<button class="btn" data-open-link="' + esc(a.deep_link) + '">打开 ↗</button>';
            html += '</div>';
          }
          html += '</div>';
          if (state.rowError[key]) html += '<div class="err">' + esc(state.rowError[key]) + '</div>';
          html += renderRowReceipt(key) + '</div>';
        }
        html += '</div>';
      }
    } else if (d.message) {
      html += '<div class="receipt"><span>✅ ' + esc(d.message) + '</span></div>';
    }

    html += '</div>';
    root.innerHTML = html;
    bindEvents();
    requestAnimationFrame(notifySize);
  }

  async function runRowAction(key, fn) {
    state.rowBusy[key] = true;
    state.rowError[key] = "";
    render();
    try {
      await fn();
    } catch (err) {
      state.rowError[key] = String(err.message || err);
    } finally {
      state.rowBusy[key] = false;
      render();
    }
  }

  function bindEvents() {
    const d = state.data || {};
    const elOpen = document.getElementById("btn-open-app");
    if (elOpen) elOpen.onclick = () => callAppTool("card_open_app", d.app_target || { target_kind: "attention" }).catch(() => {});

    document.querySelectorAll("[data-open-link]").forEach(btn => {
      btn.onclick = () => openExternalLink(btn.getAttribute("data-open-link"));
    });

    document.querySelectorAll("[data-focus-action]").forEach(btn => {
      btn.onclick = () => {
        const fid = btn.getAttribute("data-focus-id");
        const action = btn.getAttribute("data-focus-action");
        const key = "focus:" + fid;
        runRowAction(key, async () => {
          const res = await callAppTool("card_act_focus", { action, focus_id: fid });
          state.rowStatus[key] = { message: res.message || "已更新高优主题" };
        });
      };
    });

    document.querySelectorAll("[data-alert-focus]").forEach(btn => {
      btn.onclick = () => {
        const fid = btn.getAttribute("data-focus-id");
        const action = btn.getAttribute("data-alert-focus");
        const key = btn.getAttribute("data-key");
        runRowAction(key, async () => {
          const res = await callAppTool("card_act_focus", { action, focus_id: fid });
          state.rowStatus[key] = { message: res.message || "已更新高优主题" };
        });
      };
    });

    const bindTodoBtn = (btn, key, todoId, action) => {
      btn.onclick = () => runRowAction(key, async () => {
        const res = await callAppTool("card_act_todo", { action, todo_id: todoId });
        state.rowStatus[key] = { message: res.message || "已更新待办" };
      });
    };

    document.querySelectorAll("[data-todo-action]").forEach(btn => {
      const tid = btn.getAttribute("data-todo-id");
      bindTodoBtn(btn, "todo:" + tid, tid, btn.getAttribute("data-todo-action"));
    });
    document.querySelectorAll("[data-alert-todo]").forEach(btn => {
      bindTodoBtn(btn, btn.getAttribute("data-key"), btn.getAttribute("data-todo-id"), btn.getAttribute("data-alert-todo"));
    });

    document.querySelectorAll("[data-alert-action]").forEach(btn => {
      btn.onclick = () => {
        const key = btn.getAttribute("data-key");
        const action = btn.getAttribute("data-alert-action");
        const hostId = btn.getAttribute("data-host-id");
        const threadId = btn.getAttribute("data-thread-id");
        runRowAction(key, async () => {
          const res = await callAppTool("card_act_alert", {
            action,
            host_id: hostId,
            thread_id: threadId,
            defer_hours: action === "defer" ? 24 : undefined,
            duration_secs: action === "mute" ? 14400 : undefined
          });
          state.rowStatus[key] = { message: res.message || "已执行操作" };
        });
      };
    });
  }

  window.addEventListener("message", (event) => {
    const msg = event.data;
    if (!msg || typeof msg !== "object") return;
    if (msg.id !== undefined && pending.has(msg.id)) {
      const slot = pending.get(msg.id);
      pending.delete(msg.id);
      clearTimeout(slot.timer);
      if (msg.error) slot.reject(new Error(msg.error.message || JSON.stringify(msg.error)));
      else slot.resolve(msg.result);
      return;
    }
    if (msg.method === "ui/notifications/host-context-changed") {
      applyHostTheme(msg.params);
    } else if (msg.method === "ui/notifications/tool-result") {
      const p = msg.params || {};
      if (p.structuredContent) { state.data = p.structuredContent; render(); }
      else if (p.content && p.content[0] && p.content[0].text) {
        try { state.data = JSON.parse(p.content[0].text); render(); } catch (_) {}
      }
    }
  });

  async function bootstrap() {
    if (window.ResizeObserver) new ResizeObserver(() => notifySize()).observe(document.body);
    if (window.openai && window.openai.toolOutput) { state.data = window.openai.toolOutput; render(); }
    try {
      const initRes = await postRequest("ui/initialize", {
        protocolVersion: "2026-01-26",
        appInfo: { name: "codex-router-action-card", version: "1.0.0" },
        appCapabilities: {}
      });
      if (initRes && initRes.hostContext) applyHostTheme(initRes.hostContext);
      postMessageRaw({ jsonrpc: "2.0", method: "ui/notifications/initialized", params: {} });
    } catch (_) {}
  }
  bootstrap();
})();
</script>
</body>
</html>
"##;
