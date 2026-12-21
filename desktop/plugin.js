/**
 * project-ledger 桌面端插件（阶段 3）：左侧导航「项目」整页。
 *
 * 结构：左 286px 项目树（项目 / 待归类 / 短问答 + 搜索 + 新建会话）+ 右栏
 * 项目详情（README + notes）或镜像对话（同一条 state.db 会话）。
 * 台账读写走 ctx.rest('/…') → dashboard/plugin_api.py；镜像对话走网关：
 * session.history / session.resume / prompt.submit + message.* 事件。
 *
 * 纯 ESM js（无 JSX）：运行时插件只允许 import @hermes/plugin-sdk 和 react*。
 */
import { useEffect, useRef, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'
import { atom, host, MessageTextContent, ROUTES_AREA, SIDEBAR_NAV_AREA, useValue } from '@hermes/plugin-sdk'

/* 镜像对话的视图模型：mountLedger（命令式）每次 render 写这个 atom，MirrorChatView 订阅渲染。
   助手正文交给 SDK 的 MessageTextContent —— 和「对话」页同一个 Markdown 渲染器（表格/列表/代码块）。 */
const chatVmAtom = atom(null)
let chatBridge = null

const ROUTE = '/project-ledger'
const NAV_CODICON = 'project'
const DEFAULT_TREE_WIDTH = 286
const MIN_TREE_WIDTH = 240
const MAX_TREE_WIDTH = 360

/* ───────────────────────── 小工具 ───────────────────────── */

const esc = value =>
  String(value ?? '').replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch])

function inlineMd(text) {
  let out = esc(text)
  out = out.replace(/`([^`]+)`/g, '<code>$1</code>')
  out = out.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
  out = out.replace(/\[([^\]]+)\]\((https?:[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noreferrer">$1</a>')
  return out
}

/** 极简 Markdown：标题 / 无序列表 / 段落 / 行内代码、粗体、链接。 */
function mdToHtml(markdown) {
  const lines = String(markdown || '').replace(/\r\n/g, '\n').split('\n')
  const html = []
  let inList = false
  const closeList = () => {
    if (inList) {
      html.push('</ul>')
      inList = false
    }
  }
  for (const line of lines) {
    const raw = line.replace(/\s+$/, '')
    if (!raw.trim()) {
      closeList()
      continue
    }
    const heading = /^(#{1,4})\s+(.*)$/.exec(raw)
    if (heading) {
      closeList()
      const level = Math.min(4, heading[1].length)
      html.push(`<h${level}>${inlineMd(heading[2])}</h${level}>`)
      continue
    }
    const item = /^\s*[-*]\s+(.*)$/.exec(raw)
    if (item) {
      if (!inList) {
        html.push('<ul>')
        inList = true
      }
      html.push(`<li>${inlineMd(item[1])}</li>`)
      continue
    }
    closeList()
    html.push(`<p>${inlineMd(raw)}</p>`)
  }
  closeList()
  return html.join('')
}

/** 取 README 的「## 标题」段落正文（纯文本）。 */
function readmeSection(markdown, title) {
  const lines = String(markdown || '').split('\n')
  let collecting = false
  const out = []
  for (const line of lines) {
    const heading = /^##\s+(.*)$/.exec(line.trim())
    if (heading) {
      collecting = heading[1].trim() === title
      continue
    }
    if (collecting && line.trim()) out.push(line.trim())
  }
  return out.join(' ')
}

function parseReadme(markdown) {
  const updated = /最后更新[：:]\s*(.+)/.exec(markdown || '')
  return {
    latest: readmeSection(markdown, '最新进展'),
    stage: readmeSection(markdown, '当前阶段'),
    updated: updated ? updated[1].trim() : ''
  }
}

function findSession(tree, sessionId) {
  if (!tree) return null
  for (const project of tree.projects || []) {
    for (const session of project.sessions || []) {
      if (session.session_id === sessionId) return { session, project }
    }
  }
  for (const bucket of ['pending', 'one_off']) {
    for (const session of (tree[bucket] && tree[bucket].sessions) || []) {
      if (session.session_id === sessionId) return { session, project: null, bucket }
    }
  }
  return null
}

function findProject(tree, slug) {
  return ((tree && tree.projects) || []).find(project => project.slug === slug) || null
}

/* ───────────────────────── 样式（全部 .pl- 前缀，沿用原生 token） ───────────────────────── */

const CSS = `
.pl-root{ position:relative; display:flex; height:100%; min-height:0; width:100%; overflow:hidden;
  background:var(--ui-bg-editor,#14161c); color:var(--ui-text-primary,#e9eaef); font-size:13px; }
.pl-root *{ box-sizing:border-box; }
.pl-tree{ position:relative; flex:0 0 auto; display:flex; flex-direction:column; min-height:0; height:100%;
  border-right:1px solid var(--ui-stroke-tertiary,rgba(255,255,255,.09)); background:var(--ui-bg-sidebar,transparent); }
.pl-tree-scroll{ flex:1 1 auto; min-height:0; overflow-y:auto; padding:4px 6px 14px; }
.pl-tree-top{ padding:8px 6px 4px; display:flex; flex-direction:column; gap:6px; }
.pl-newbtn{ display:flex; align-items:center; gap:6px; height:28px; border:0; background:transparent; color:var(--ui-text-secondary,#b9bdc9);
  border-radius:6px; padding:0 8px; font-size:13px; cursor:pointer; text-align:left; font-family:inherit; }
.pl-newbtn:hover{ background:var(--ui-bg-quaternary,rgba(255,255,255,.055)); color:var(--ui-text-primary,#e9eaef); }
.pl-search{ display:flex; align-items:center; gap:6px; height:28px; padding:0 8px; border-radius:7px;
  background:var(--ui-bg-secondary,rgba(255,255,255,.07)); border:1px solid var(--ui-stroke-tertiary,rgba(255,255,255,.08)); }
.pl-search input{ flex:1; min-width:0; border:0; outline:0; background:transparent; color:var(--ui-text-primary,#e9eaef);
  font-size:12.5px; font-family:inherit; }
.pl-root input::placeholder,.pl-root textarea::placeholder{ color:var(--ui-text-tertiary,#8f95a3); opacity:1; }
.pl-sec-btn{ margin-left:2px; width:18px; height:18px; flex:0 0 18px; border:0; border-radius:4px; background:transparent;
  color:var(--ui-text-tertiary,#8f95a3); cursor:pointer; display:inline-flex; align-items:center; justify-content:center; padding:0; }
.pl-sec-btn:hover{ background:var(--ui-bg-quaternary,rgba(255,255,255,.07)); color:var(--ui-text-primary,#e9eaef); }
.pl-sec-btn .codicon{ font-size:12px; }
.pl-resize{ position:absolute; top:0; right:-3px; width:6px; height:100%; cursor:col-resize; z-index:5; }
.pl-resize:hover{ background:color-mix(in srgb, var(--ui-accent,#6ea8fe) 35%, transparent); }
.pl-sec-head{ display:flex; align-items:center; gap:6px; padding:8px 8px 4px; color:var(--ui-text-tertiary,#8f95a3);
  font-size:11px; letter-spacing:.06em; text-transform:uppercase; }
.pl-sec-head .pl-count{ margin-left:auto; font-size:11px; }
.pl-row{ display:flex; align-items:center; gap:4px; min-height:28px; padding:2px 6px; border-radius:6px;
  cursor:pointer; user-select:none; color:var(--ui-text-secondary,#c3c7d1); }
.pl-row:hover{ background:var(--ui-bg-quaternary,rgba(255,255,255,.055)); }
.pl-row.selected{ background:var(--ui-bg-tertiary,rgba(255,255,255,.09)); color:var(--ui-text-primary,#e9eaef); }
.pl-row.drop-target{ outline:1px dashed var(--ui-accent,#6ea8fe); outline-offset:-1px;
  background:color-mix(in srgb, var(--ui-accent,#6ea8fe) 12%, transparent); }
.pl-chev{ width:18px; height:20px; flex:0 0 18px; border:0; background:transparent; color:var(--ui-text-tertiary,#8f95a3);
  cursor:pointer; display:inline-flex; align-items:center; justify-content:center; border-radius:4px; padding:0; }
.pl-chev:hover{ background:var(--ui-bg-quaternary,rgba(255,255,255,.07)); }
.pl-proj-name{ flex:1 1 auto; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-weight:500; }
.pl-badge{ flex:0 0 auto; font-size:11px; color:var(--ui-text-tertiary,#8f95a3); min-width:14px; text-align:right; }
.pl-dot{ width:7px; height:7px; border-radius:50%; flex:0 0 auto; background:var(--ui-green,#4cc38a); }
.pl-dot.done{ background:var(--ui-text-quaternary,#6b7280); }
.pl-row .pl-when{ font-size:11px; color:var(--ui-text-quaternary,#7c8290); flex:0 0 auto; }
.pl-sess{ padding-left:24px; font-size:12.5px; min-height:26px; }
.pl-sess-title{ flex:1 1 auto; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.pl-sess-date{ font-size:11px; color:var(--ui-text-quaternary,#7c8290); flex:0 0 auto; }
.pl-group{ margin-top:8px; border-top:1px solid var(--ui-stroke-quaternary,rgba(255,255,255,.06)); padding-top:4px; }
.pl-group-head{ display:flex; align-items:center; gap:6px; padding:6px 8px 2px; color:var(--ui-text-secondary,#b9bdc9);
  font-size:12px; font-weight:600; cursor:pointer; border-radius:6px; }
.pl-group-head:hover{ background:var(--ui-bg-quaternary,rgba(255,255,255,.04)); }
.pl-group-head.drop-target{ outline:1px dashed var(--ui-accent,#6ea8fe); outline-offset:-1px; }
.pl-search-note{ padding:8px; color:var(--ui-text-tertiary,#8f95a3); font-size:11.5px; }

.pl-detail{ flex:1 1 auto; min-width:0; min-height:0; height:100%; display:flex; flex-direction:column; overflow:hidden; }
.pl-backfill{ flex:0 0 auto; display:flex; align-items:center; gap:10px; margin:14px 34px 0; padding:9px 12px; border-radius:9px;
  background:color-mix(in srgb, var(--ui-accent,#6ea8fe) 12%, transparent);
  border:1px solid color-mix(in srgb, var(--ui-accent,#6ea8fe) 35%, transparent);
  color:var(--ui-text-secondary,#c3c7d1); font-size:12.5px; line-height:1.5; }
.pl-backfill span{ flex:1 1 auto; min-width:0; }
.pl-backfill .pl-btn{ flex:0 0 auto; }
.pl-detail-scroll{ flex:1 1 auto; min-height:0; overflow-y:auto; padding:26px 34px 40px; }
.pl-empty{ margin:auto; color:var(--ui-text-tertiary,#8f95a3); font-size:13px; display:flex; height:100%; align-items:center; justify-content:center; }
.pl-proj-head h1{ margin:0 0 4px; font-size:20px; font-weight:650; letter-spacing:.1px; }
.pl-proj-meta{ color:var(--ui-text-tertiary,#8f95a3); font-size:12px; margin-bottom:18px; display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
.pl-pill{ display:inline-flex; align-items:center; height:20px; padding:0 8px; border-radius:10px; font-size:11px;
  background:var(--ui-bg-tertiary,rgba(255,255,255,.07)); color:var(--ui-text-secondary,#c3c7d1); }
.pl-md{ line-height:1.65; color:var(--ui-text-primary,#e9eaef); max-width:820px; }
.pl-md h1{ font-size:19px; margin:0 0 6px; }
.pl-md h2{ font-size:13px; letter-spacing:.04em; text-transform:uppercase; color:var(--ui-text-tertiary,#8f95a3);
  margin:20px 0 6px; font-weight:600; }
.pl-md h3,.pl-md h4{ font-size:13px; margin:14px 0 4px; }
.pl-md p{ margin:4px 0; }
.pl-md ul{ margin:4px 0 4px 18px; padding:0; }
.pl-md li{ margin:2px 0; }
.pl-md code{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; padding:1px 4px; border-radius:4px;
  background:var(--ui-bg-tertiary,rgba(255,255,255,.07)); }
.pl-notes{ margin-top:26px; max-width:820px; }
.pl-notes-head{ display:flex; align-items:center; gap:10px; margin-bottom:6px; color:var(--ui-text-secondary,#b9bdc9); font-size:12.5px; font-weight:600; }
.pl-notes-status{ font-weight:400; color:var(--ui-text-tertiary,#8f95a3); font-size:11.5px; }
.pl-notes-head button{ margin-left:auto; }
.pl-btn{ height:26px; padding:0 12px; border-radius:6px; border:1px solid var(--ui-stroke-secondary,rgba(255,255,255,.14));
  background:var(--ui-bg-secondary,rgba(255,255,255,.06)); color:var(--ui-text-primary,#e9eaef); font-size:12.5px;
  cursor:pointer; font-family:inherit; }
.pl-btn:hover{ background:var(--ui-bg-tertiary,rgba(255,255,255,.1)); }
.pl-btn.primary{ background:var(--ui-accent,#6ea8fe); color:#0b0d11; border-color:transparent; font-weight:600; }
.pl-btn.primary:hover{ filter:brightness(1.06); }
.pl-btn:disabled{ opacity:.55; cursor:default; }
.pl-notes textarea{ width:100%; min-height:92px; resize:vertical; border-radius:8px; padding:10px 12px; font-family:inherit;
  font-size:13px; line-height:1.6; color:var(--ui-text-primary,#e9eaef); background:var(--ui-bg-secondary,rgba(255,255,255,.07));
  border:1px solid var(--ui-stroke-tertiary,rgba(255,255,255,.09)); outline:none; }
.pl-notes textarea:focus{ border-color:color-mix(in srgb, var(--ui-accent,#6ea8fe) 55%, transparent); }
.pl-path{ margin-top:18px; color:var(--ui-text-quaternary,#7c8290); font-size:11.5px; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }

.pl-chat{ display:flex; flex-direction:column; height:100%; min-height:0; }
/* 镜像对话由 React 岛渲染（MirrorChatView）：覆盖在右栏上，左侧留给命令式的项目树。 */
.pl-chat-react{ position:absolute; top:0; right:0; bottom:0; z-index:4; background:var(--ui-bg-editor,#14161c); }
.pl-msg-body.pl-msg-md{ padding:8px 12px 10px; line-height:1.5; }
.pl-msg-md .aui-md{ width:100%; min-width:0; }
.pl-msg-md .aui-md > :first-child{ margin-top:0; }
.pl-msg-md .aui-md > :last-child{ margin-bottom:0; }
.pl-chat-head{ flex:0 0 auto; display:flex; align-items:center; gap:10px; padding:14px 20px 10px;
  border-bottom:1px solid var(--ui-stroke-tertiary,rgba(255,255,255,.09)); }
.pl-chat-title{ font-weight:600; font-size:14px; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.pl-chat-meta{ color:var(--ui-text-tertiary,#8f95a3); font-size:11.5px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.pl-linkbtn{ border:0; background:transparent; color:var(--ui-text-secondary,#b9bdc9); font-size:12.5px; cursor:pointer;
  padding:4px 6px; border-radius:6px; white-space:nowrap; font-family:inherit; }
.pl-linkbtn:hover{ background:var(--ui-bg-quaternary,rgba(255,255,255,.06)); color:var(--ui-text-primary,#e9eaef); }
.pl-chat-head .pl-spacer{ flex:1; }
.pl-msgs{ flex:1 1 auto; min-height:0; overflow-y:auto; padding:18px 26px 10px; display:flex; flex-direction:column; gap:12px; }
.pl-msg{ max-width:760px; }
.pl-msg-role{ font-size:11px; color:var(--ui-text-tertiary,#8f95a3); margin-bottom:3px; }
.pl-msg-body{ padding:8px 12px; border-radius:10px; line-height:1.65; white-space:normal; word-break:break-word; }
.pl-msg.user .pl-msg-body{ background:var(--ui-bg-secondary,rgba(255,255,255,.07)); white-space:pre-wrap; }
.pl-msg.assistant .pl-msg-body{ background:var(--ui-bg-card,rgba(255,255,255,.03)); border:1px solid var(--ui-stroke-quaternary,rgba(255,255,255,.06)); }
.pl-msg.pending .pl-msg-body{ color:var(--ui-text-secondary,#c3c7d1); }
.pl-msg-err{ color:var(--ui-danger,#e06c75); font-size:12.5px; }
.pl-composer{ flex:0 0 auto; display:flex; gap:8px; align-items:flex-end; padding:10px 20px 16px;
  border-top:1px solid var(--ui-stroke-tertiary,rgba(255,255,255,.09)); }
.pl-composer textarea{ flex:1; min-height:40px; max-height:160px; resize:vertical; border-radius:9px; padding:9px 12px;
  font-family:inherit; font-size:13px; line-height:1.55; color:var(--ui-text-primary,#e9eaef);
  background:var(--ui-bg-secondary,rgba(255,255,255,.07)); border:1px solid var(--ui-stroke-tertiary,rgba(255,255,255,.09)); outline:none; }
.pl-composer textarea:focus{ border-color:color-mix(in srgb, var(--ui-accent,#6ea8fe) 55%, transparent); }

.pl-float{ position:fixed; z-index:60; }
.pl-menu{ min-width:190px; padding:5px; border-radius:10px; background:var(--ui-bg-elevated,#1c1f27); color:var(--ui-text-primary,#e9eaef);
  border:1px solid var(--ui-stroke-secondary,rgba(255,255,255,.14)); box-shadow:0 12px 34px rgba(0,0,0,.4); font-size:12.5px; }
.pl-menu button{ display:block; width:100%; text-align:left; border:0; background:transparent; color:inherit; font-family:inherit;
  font-size:12.5px; padding:6px 9px; border-radius:6px; cursor:pointer; }
.pl-menu button:hover{ background:var(--ui-bg-quaternary,rgba(255,255,255,.08)); }
.pl-menu button.danger{ color:var(--ui-danger,#e06c75); }
.pl-menu .sep{ height:1px; background:var(--ui-stroke-tertiary,rgba(255,255,255,.09)); margin:4px 2px; }
.pl-pop{ width:300px; padding:12px; border-radius:12px; background:var(--ui-bg-elevated,#1c1f27);
  border:1px solid var(--ui-stroke-secondary,rgba(255,255,255,.14)); box-shadow:0 14px 38px rgba(0,0,0,.42); }
.pl-pop-head{ display:flex; align-items:center; gap:8px; font-weight:600; margin-bottom:6px; }
.pl-pop-label{ color:var(--ui-text-tertiary,#8f95a3); font-size:11px; letter-spacing:.04em; margin-top:8px; }
.pl-pop p{ margin:3px 0; line-height:1.55; font-size:12.5px; }
.pl-pop-foot{ margin-top:10px; display:flex; align-items:center; gap:8px; color:var(--ui-text-tertiary,#8f95a3); font-size:11.5px; }
.pl-pop-foot button{ margin-left:auto; }
.pl-backdrop{ position:fixed; inset:0; z-index:70; background:rgba(0,0,0,.42); display:grid; place-items:center; }
.pl-dialog{ width:min(420px, 90vw); max-height:80vh; overflow:auto; background:var(--ui-bg-elevated,#1c1f27); border-radius:14px;
  border:1px solid var(--ui-stroke-secondary,rgba(255,255,255,.14)); padding:18px; box-shadow:0 22px 60px rgba(0,0,0,.5); }
.pl-dialog h3{ margin:0 0 6px; font-size:15px; }
.pl-dialog .hint{ color:var(--ui-text-tertiary,#8f95a3); font-size:12px; margin-bottom:12px; line-height:1.55; }
.pl-dialog input{ width:100%; height:32px; border-radius:7px; padding:0 10px; font-size:13px; font-family:inherit;
  background:var(--ui-bg-secondary,rgba(255,255,255,.07)); color:var(--ui-text-primary,#e9eaef);
  border:1px solid var(--ui-stroke-tertiary,rgba(255,255,255,.1)); outline:none; }
.pl-dialog input:focus{ border-color:color-mix(in srgb, var(--ui-accent,#6ea8fe) 55%, transparent); }
.pl-choices{ display:flex; flex-direction:column; gap:4px; margin:10px 0 4px; }
.pl-choice{ display:flex; align-items:center; gap:8px; padding:7px 9px; border-radius:7px; border:0; background:transparent;
  color:var(--ui-text-primary,#e9eaef); font-size:13px; cursor:pointer; text-align:left; font-family:inherit; width:100%; }
.pl-choice:hover{ background:var(--ui-bg-quaternary,rgba(255,255,255,.07)); }
.pl-choice.on{ background:var(--ui-bg-tertiary,rgba(255,255,255,.09)); }
.pl-choice .pl-tick{ margin-left:auto; color:var(--ui-accent,#6ea8fe); }
.pl-dialog-actions{ display:flex; justify-content:flex-end; gap:8px; margin-top:14px; }
.pl-toast{ position:fixed; left:50%; bottom:26px; transform:translateX(-50%); z-index:80; display:flex; align-items:center; gap:10px;
  background:var(--ui-bg-elevated,#1c1f27); color:var(--ui-text-primary,#e9eaef); border-radius:10px; padding:9px 14px;
  border:1px solid var(--ui-stroke-secondary,rgba(255,255,255,.14)); box-shadow:0 10px 30px rgba(0,0,0,.4); font-size:12.5px; }
.pl-toast button{ border:0; background:transparent; color:var(--ui-accent,#6ea8fe); font-weight:600; cursor:pointer; font-family:inherit; }
`

function ensureStyle() {
  if (document.getElementById('project-ledger-style')) return
  const style = document.createElement('style')
  style.id = 'project-ledger-style'
  style.textContent = CSS
  document.head.appendChild(style)
}

/* ───────────────────────── 页面主体（原生 DOM，自管理） ───────────────────────── */

function mountLedger(root, ctx) {
  ensureStyle()
  const savedWidth = Number(ctx.storage.get('treeWidth', DEFAULT_TREE_WIDTH)) || DEFAULT_TREE_WIDTH
  const state = {
    tree: null,
    error: '',
    view: { type: 'empty' },
    detail: null,
    collapsed: new Set(),
    hiddenBuckets: new Set(),
    search: '',
    chat: { sessionId: null, title: '', messages: [], pending: null, loading: false, error: '', busy: false, resumed: false },
    draft: '',
    notesDirty: false,
    notesSavedAt: '',
    treeWidth: Math.min(MAX_TREE_WIDTH, Math.max(MIN_TREE_WIDTH, savedWidth)),
    lastMove: null,
    backfill: null,
    backfillPoll: 0
  }

  root.innerHTML = `
    <div class="pl-root" data-role="shell">
      <div class="pl-tree" data-role="tree-col" style="width:${state.treeWidth}px">
        <div class="pl-tree-top">
          <button class="pl-newbtn" data-act="new-session"><i class="codicon codicon-add"></i><span>新建会话</span></button>
          <label class="pl-search"><i class="codicon codicon-search"></i><input data-role="search" placeholder="搜索会话" aria-label="搜索会话"></label>
        </div>
        <div class="pl-tree-scroll" data-role="tree"></div>
        <div class="pl-resize" data-role="resize" title="拖动调整宽度"></div>
      </div>
      <div class="pl-detail" data-role="detail"></div>
      <div data-role="float"></div>
    </div>`

  const $ = sel => root.querySelector(sel)
  const treeCol = $('[data-role="tree-col"]')
  const treeEl = $('[data-role="tree"]')
  const detailEl = $('[data-role="detail"]')
  const floatEl = $('[data-role="float"]')
  const searchEl = $('[data-role="search"]')

  let disposed = false
  let frame = 0
  let toastTimer = 0
  let saveNotesTimer = 0
  let dragSessionId = null

  const schedule = () => {
    if (disposed || frame) return
    frame = requestAnimationFrame(() => {
      frame = 0
      if (!disposed) render()
    })
  }

  /* ── 数据加载 ── */
  async function loadTree() {
    try {
      state.tree = await ctx.rest('/tree')
      state.error = ''
    } catch (error) {
      state.error = String((error && error.message) || error)
    }
    schedule()
  }

  async function loadProject(slug) {
    try {
      state.detail = await ctx.rest(`/project/${encodeURIComponent(slug)}`)
      state.view = { type: 'project', slug }
      state.notesDirty = false
      state.notesSavedAt = (state.detail.notes || '').trim() ? '已保存' : ''
    } catch (error) {
      toast(`打开项目失败：${(error && error.message) || error}`)
    }
    schedule()
  }

  /* ── 首次安装的回填横幅：预估 + 一键回填 + 进度轮询 ── */
  async function loadBackfill() {
    try {
      state.backfill = await ctx.rest('/backfill')
    } catch {
      state.backfill = null
    }
    schedule()
  }

  function bannerHtml() {
    const info = state.backfill
    if (!info) return ''
    const st = info.state || {}
    if (info.running) {
      const phase = { plan: '准备', summary: '摘要', classify: '归类', pages: '项目页' }[st.phase] || '处理'
      const total = Number(st.total) || 0
      const done = Number(st.done) || 0
      const label = total ? `${phase} ${done}/${total}` : phase
      return `<div class="pl-backfill" data-role="backfill"><span data-role="backfill-text">正在回填历史会话：${esc(label)}。后台进行中，可以先做别的。</span></div>`
    }
    if (!info.show) return ''
    const plan = info.plan || {}
    const days = Number(plan.days) || 7
    const sessions = Number(plan.sessions) || 0
    const parts = [`摘要 ${Number(plan.summary_calls) || 0} 次`]
    if (Number(plan.classify_calls)) parts.push(`归类 ${Number(plan.classify_calls)} 次`)
    if (plan.page_calls === null || plan.page_calls === undefined) parts.push('项目页每个项目 1 次')
    else if (Number(plan.page_calls)) parts.push(`项目页 ${Number(plan.page_calls)} 次`)
    const lead = (st.status === 'failed' || st.status === 'interrupted')
      ? `上次回填没有完成${st.message ? `：${st.message}` : ''}。`
      : ''
    return `<div class="pl-backfill" data-role="backfill">
      <span data-role="backfill-text">${esc(lead)}最近 ${days} 天有 ${sessions} 条历史会话还没入账，预计约 ${Number(plan.total_calls) || 0} 次模型调用（${esc(parts.join(' + '))}）。</span>
      <button class="pl-btn primary" data-act="run-backfill">一键回填</button>
      <button class="pl-btn" data-act="dismiss-backfill">不用了</button>
    </div>`
  }

  async function runBackfill() {
    try {
      await ctx.rest('/backfill', { method: 'POST' })
    } catch (error) {
      toast(`回填启动失败：${(error && error.message) || error}`)
      return
    }
    await loadBackfill()
    if (state.backfill && state.backfill.running) startBackfillPoll()
  }

  async function dismissBackfill() {
    try {
      await ctx.rest('/backfill/dismiss', { method: 'POST' })
    } catch (error) {
      toast(`操作失败：${(error && error.message) || error}`)
      return
    }
    await loadBackfill()
  }

  function startBackfillPoll() {
    if (state.backfillPoll) return
    state.backfillPoll = setInterval(async () => {
      if (disposed) return
      await loadBackfill()
      if (state.backfill && state.backfill.running) return
      clearInterval(state.backfillPoll)
      state.backfillPoll = 0
      const st = (state.backfill && state.backfill.state) || {}
      if (st.status === 'done') {
        toast(`回填完成：摘要 ${st.summary_done || 0} 条，归类 ${st.classified || 0} 条，项目页 ${st.pages || 0} 个`)
        await loadTree()
        if (state.view.type === 'project' && state.view.slug) await loadProject(state.view.slug)
      } else if (st.status === 'failed') {
        toast(`回填失败：${st.message || '未知错误'}`)
      }
    }, 2000)
  }

  async function selectSession(sessionId) {
    const found = findSession(state.tree, sessionId)
    state.view = { type: 'chat', sessionId, slug: (found && found.project && found.project.slug) || state.view.slug || null }
    state.chat = {
      sessionId,
      title: (found && found.session && found.session.title) || sessionId.slice(0, 18),
      messages: [],
      pending: null,
      loading: true,
      error: '',
      busy: false,
      resumed: false
    }
    state.draft = ''
    closeFloating()
    schedule()
    try {
      const result = await host.request('session.history', { session_id: sessionId })
      if (disposed || state.chat.sessionId !== sessionId) return
      state.chat.messages = normalizeHistory(result)
    } catch (error) {
      if (state.chat.sessionId === sessionId) state.chat.error = `读取会话历史失败：${(error && error.message) || error}`
    }
    state.chat.loading = false
    schedule()
  }

  function normalizeHistory(result) {
    const raw = result && Array.isArray(result.messages) ? result.messages : []
    const out = []
    for (const item of raw) {
      const role = item && item.role
      if (role !== 'user' && role !== 'assistant') continue
      if (item.display_kind === 'hidden') continue
      const text = typeof item.text === 'string' ? item.text : ''
      if (!text.trim()) continue
      out.push({ role, text, rowId: item.row_id ?? null })
    }
    return out
  }

  /* ── 镜像对话：发送 + 事件流 ── */
  async function sendChat(explicitText) {
    const chat = state.chat
    const text = (typeof explicitText === 'string' ? explicitText : state.draft || '').trim()
    if (!text || chat.busy || !chat.sessionId) return false
    chat.busy = true
    chat.error = ''
    state.draft = ''
    chat.messages.push({ role: 'user', text, rowId: null })
    schedule()
    try {
      if (!chat.resumed) {
        await host.request('session.resume', { session_id: chat.sessionId })
        chat.resumed = true
      }
      await host.request('prompt.submit', { session_id: chat.sessionId, text })
    } catch (error) {
      chat.error = `发送失败：${(error && error.message) || error}`
      chat.busy = false
      schedule()
      return false
    }
    return true
  }

  async function onGatewayEvent(event) {
    if (!event || !state.chat.sessionId) return
    if (event.session_id !== state.chat.sessionId) return
    const chat = state.chat
    const payload = event.payload || {}
    if (event.type === 'message.start') {
      chat.pending = { text: '', turnId: payload.turn_id || null }
      schedule()
      return
    }
    if (event.type === 'message.delta') {
      if (typeof payload.text === 'string' && payload.text) {
        if (!chat.pending) chat.pending = { text: '', turnId: payload.turn_id || null }
        chat.pending.text += payload.text
        schedule()
      }
      return
    }
    if (event.type === 'message.complete') {
      chat.pending = null
      chat.busy = false
      const sessionId = event.session_id
      try {
        const result = await host.request('session.history', { session_id: sessionId })
        if (state.chat.sessionId === sessionId) chat.messages = normalizeHistory(result)
      } catch (error) {
        const fallback = typeof payload.text === 'string' ? payload.text : ''
        if (fallback) chat.messages.push({ role: 'assistant', text: fallback, rowId: null })
      }
      if (state.chat.sessionId === sessionId && payload.status === 'error') {
        chat.error = `本轮出错：${payload.error || payload.text || '未知错误'}`
      }
      schedule()
      loadTree()
    }
  }

  /* ── 写操作 ── */
  async function assignSession(sessionId, bucket, project, { recordUndo = true, silent = false } = {}) {
    const before = findSession(state.tree, sessionId)
    let prev = null
    if (before) {
      if (before.project) prev = { bucket: 'project', project: before.project.slug }
      else prev = { bucket: before.bucket || 'pending', project: null }
    }
    try {
      await ctx.rest(`/session/${encodeURIComponent(sessionId)}/assign`, {
        method: 'POST',
        body: { bucket, project: bucket === 'project' ? project : null }
      })
      if (recordUndo) state.lastMove = { sessionId, prev }
      await loadTree()
      if (state.view.type === 'project' && state.view.slug) await loadProject(state.view.slug)
      if (!silent) {
        const label = bucket === 'project' ? (findProject(state.tree, project) || { name: project }).name : bucket === 'one_off' ? '短问答' : '待归类'
        toast(`已移到「${label}」`, recordUndo ? '撤销' : null, recordUndo ? () => undoMove() : null)
      }
    } catch (error) {
      toast(`移动失败：${(error && error.message) || error}`)
    }
  }

  async function undoMove() {
    const move = state.lastMove
    if (!move || !move.prev) return
    state.lastMove = null
    if (move.prev.bucket === 'project' && move.prev.project) {
      await assignSession(move.sessionId, 'project', move.prev.project, { recordUndo: false, silent: true })
    } else {
      await assignSession(move.sessionId, move.prev.bucket === 'one_off' ? 'one_off' : 'pending', null, { recordUndo: false, silent: true })
    }
    toast('已撤销')
  }

  async function saveNotes({ silent = false } = {}) {
    if (state.view.type !== 'project' || !state.view.slug) return
    const area = $('[data-role="notes"]')
    const text = area ? area.value : (state.detail && state.detail.notes) || ''
    try {
      await ctx.rest(`/project/${encodeURIComponent(state.view.slug)}/notes`, { method: 'PUT', body: { text } })
      if (state.detail) state.detail.notes = text
      state.notesDirty = false
      state.notesSavedAt = `已保存 ${new Date().toLocaleTimeString('zh-CN', { hour12: false })}`
      if (!silent) toast('备注已保存')
      schedule()
    } catch (error) {
      toast(`保存失败：${(error && error.message) || error}`)
    }
  }

  async function renameProject(slug, name) {
    await ctx.rest(`/project/${encodeURIComponent(slug)}/rename`, { method: 'POST', body: { name } })
    await loadTree()
    if (state.view.slug === slug) await loadProject(slug)
  }

  async function setProjectStatus(slug, status) {
    await ctx.rest(`/project/${encodeURIComponent(slug)}/status`, { method: 'POST', body: { status } })
    await loadTree()
    if (state.view.slug === slug) await loadProject(slug)
  }

  async function setProjectTags(slug, tags) {
    await ctx.rest(`/project/${encodeURIComponent(slug)}/tags`, { method: 'POST', body: { tags } })
    await loadTree()
    if (state.view.slug === slug) await loadProject(slug)
  }

  async function mergeProject(slug, into) {
    const result = await ctx.rest(`/project/${encodeURIComponent(slug)}/merge`, { method: 'POST', body: { into } })
    await loadTree()
    if (state.view.slug === slug || state.view.slug === into) await loadProject(into)
    toast(`已合并，移动 ${result.moved} 条会话；原项目标记已结项`)
  }

  async function renameSession(sessionId, name) {
    await ctx.rest(`/session/${encodeURIComponent(sessionId)}/rename`, { method: 'POST', body: { name } })
    await loadTree()
    if (state.chat.sessionId === sessionId) {
      const found = findSession(state.tree, sessionId)
      if (found && found.session) state.chat.title = found.session.title
    }
  }

  /* ── 渲染：树 ── */
  function sessionRowHtml(session, { showProject = false } = {}) {
    const selected = state.view.type === 'chat' && state.view.sessionId === session.session_id
    return `<div class="pl-row pl-sess${selected ? ' selected' : ''}" data-session-row data-id="${esc(session.session_id)}" draggable="true" data-act="open-session" title="${esc(session.title)}">
      <span class="pl-sess-title">${esc(session.title)}</span>
      ${showProject ? `<span class="pl-badge">${esc(session.project || '')}</span>` : ''}
      <span class="pl-sess-date">${esc(session.last_activity_text || '')}</span>
    </div>`
  }

  function treeHtml() {
    const tree = state.tree
    if (state.error) return `<div class="pl-search-note">台账读取失败：${esc(state.error)}</div>`
    if (!tree) return '<div class="pl-search-note">加载中…</div>'
    const query = state.search.trim().toLowerCase()
    if (query) {
      const hits = []
      for (const project of tree.projects || []) {
        for (const session of project.sessions || []) {
          if (`${session.title} ${session.summary}`.toLowerCase().includes(query)) hits.push({ session, projectName: project.name })
        }
      }
      for (const bucket of ['pending', 'one_off']) {
        for (const session of (tree[bucket] && tree[bucket].sessions) || []) {
          if (`${session.title} ${session.summary}`.toLowerCase().includes(query)) hits.push({ session, projectName: bucket === 'one_off' ? '短问答' : '待归类' })
        }
      }
      if (!hits.length) return '<div class="pl-search-note">没有匹配的会话</div>'
      return `<div class="pl-sec-head"><span>搜索结果</span><span class="pl-count">${hits.length}</span></div>` +
        hits.map(hit => `<div class="pl-row pl-sess" data-session-row data-id="${esc(hit.session.session_id)}" draggable="true" data-act="open-session">
          <span class="pl-sess-title">${esc(hit.session.title)}</span>
          <span class="pl-badge">${esc(hit.projectName)}</span>
          <span class="pl-sess-date">${esc(hit.session.last_activity_text || '')}</span>
        </div>`).join('')
    }

    const parts = []
    const projectsAll = tree.projects || []
    const anyProjectOpen = projectsAll.some(project => !state.collapsed.has(project.slug))
    const foldLabel = anyProjectOpen ? '折叠全部项目' : '展开全部项目'
    parts.push(`<div class="pl-sec-head"><span>项目</span><span class="pl-count">${projectsAll.length}</span><button class="pl-sec-btn" data-act="toggle-all-projects" title="${foldLabel}" aria-label="${foldLabel}"><i class="codicon codicon-${anyProjectOpen ? 'collapse-all' : 'expand-all'}"></i></button></div>`)
    if (!(tree.projects || []).length) parts.push('<div class="pl-search-note">还没有项目。会话归类后会出现在这里。</div>')
    for (const project of tree.projects || []) {
      const open = !state.collapsed.has(project.slug)
      const selected = state.view.type === 'project' && state.view.slug === project.slug
      parts.push(`<div class="pl-row pl-proj${selected ? ' selected' : ''}" data-project-row data-slug="${esc(project.slug)}" data-drop-project="${esc(project.slug)}">
        <button class="pl-chev" data-act="toggle-project" data-slug="${esc(project.slug)}" aria-label="展开或收起"><i class="codicon codicon-chevron-${open ? 'down' : 'right'}"></i></button>
        <span class="pl-proj-name" data-act="open-project" data-slug="${esc(project.slug)}">${esc(project.name)}</span>
        <span class="pl-badge">${project.session_count}</span>
        <span class="pl-dot ${project.status === 'done' ? 'done' : ''}" title="${esc(project.status_label || '')}"></span>
        <span class="pl-when">${esc(project.updated_text || '')}</span>
      </div>`)
      if (open) {
        if (!project.sessions.length) {
          parts.push('<div class="pl-search-note" style="padding:2px 8px 4px 24px">暂无会话</div>')
        }
        for (const session of project.sessions) parts.push(sessionRowHtml(session))
      }
    }

    for (const bucket of ['pending', 'one_off']) {
      const group = tree[bucket] || { sessions: [] }
      if (bucket === 'one_off' && group.sessions.length === 0) continue
      const hidden = state.hiddenBuckets.has(bucket)
      const label = bucket === 'one_off' ? '短问答' : '待归类'
      parts.push(`<div class="pl-group">
        <div class="pl-group-head" data-drop-bucket="${bucket}" data-act="toggle-bucket" data-bucket="${bucket}">
          <i class="codicon codicon-chevron-${hidden ? 'right' : 'down'}"></i><span>${label}</span><span class="pl-count" style="margin-left:auto">${group.sessions.length}</span>
        </div>
        ${hidden ? '' : group.sessions.map(session => sessionRowHtml(session)).join('')}
      </div>`)
    }
    return parts.join('')
  }

  /* ── 渲染：右栏 ── */
  /* 把当前镜像对话状态推给 React 岛（MirrorChatView 订阅 chatVmAtom）。 */
  function publishChat() {
    if (state.view.type !== 'chat') {
      if (chatVmAtom.get() !== null) chatVmAtom.set(null)
      return
    }
    const chat = state.chat
    const found = findSession(state.tree, chat.sessionId)
    const projectName =
      (state.view.slug && (findProject(state.tree, state.view.slug) || { name: state.view.slug }).name) ||
      (found && found.project ? found.project.name : '')
    chatVmAtom.set({
      sessionId: chat.sessionId,
      title: chat.title || '',
      projectName: projectName || '',
      left: state.treeWidth,
      loading: Boolean(chat.loading),
      error: chat.error || '',
      busy: Boolean(chat.busy),
      messages: chat.messages.map(message => ({ role: message.role, text: message.text })),
      pending: chat.pending ? { text: chat.pending.text || '' } : null
    })
  }

  function projectHtml() {
    const detail = state.detail
    if (!detail || state.view.type !== 'project') return '<div class="pl-empty">从左侧选一个项目或会话</div>'
    const parsed = parseReadme(detail.readme)
    const statusPill = `<span class="pl-pill">${esc(detail.status_label || '')}</span>`
    const tagPill = (detail.tags || []).map(tag => `<span class="pl-pill">${esc(tag === 'work' ? '工作' : tag === 'life' ? '生活' : tag)}</span>`).join('')
    return `<div class="pl-detail-scroll">
      <div class="pl-proj-head">
        <h1>${esc(detail.name)}</h1>
        <div class="pl-proj-meta">${tagPill}${statusPill}<span>更新 ${esc(detail.updated_text || parsed.updated || '')}</span><span>· ${detail.session_count} 条会话</span></div>
      </div>
      <div class="pl-md" data-role="readme">${mdToHtml(detail.readme || (detail.session_count === 0 ? '这个项目还没有关联会话。把会话拖到这里，或右键会话选「改归属…」归到本项目后，摘要和项目页会自动生成。' : '还没有项目页。等摘要生成后会出现。'))}</div>
      <section class="pl-notes">
        <div class="pl-notes-head">
          <span>我的备注</span>
          <span class="pl-notes-status" data-role="notes-status">${esc(state.notesSavedAt || '')}</span>
          <button class="pl-btn" data-act="save-notes">保存</button>
        </div>
        <textarea data-role="notes" placeholder="写点自己的备注（保存在 notes.md，不会被自动摘要覆盖）">${esc(detail.notes || '')}</textarea>
      </section>
      <div class="pl-path">README：${esc(detail.readme_path || '')}</div>
    </div>`
  }

  function render() {
    treeEl.innerHTML = treeHtml()
    if (state.view.type === 'chat') {
      // 对话视图由 React 岛（MirrorChatView）画在右栏上；这里只清空命令式的详情区并推状态。
      if (detailEl.firstChild) detailEl.innerHTML = ''
      publishChat()
      return
    }
    publishChat()
    if (state.notesDirty && detailEl.querySelector('[data-role="notes"]')) return
    detailEl.innerHTML = bannerHtml() + projectHtml()
  }

  /* ── 浮层：菜单 / 浮卡 / 弹窗 / toast ── */
  function closeFloating() {
    floatEl.innerHTML = ''
  }

  function placeAt(el, x, y) {
    el.style.left = '0px'
    el.style.top = '0px'
    const rect = el.getBoundingClientRect()
    el.style.left = Math.max(8, Math.min(x, window.innerWidth - rect.width - 8)) + 'px'
    el.style.top = Math.max(8, Math.min(y, window.innerHeight - rect.height - 8)) + 'px'
  }

  function openProjectMenu(x, y, slug) {
    closeFloating()
    const project = findProject(state.tree, slug)
    if (!project) return
    const menu = document.createElement('div')
    menu.className = 'pl-float pl-menu'
    menu.innerHTML = `
      <button data-menu="preview">查看最新进展</button>
      <button data-menu="open">打开项目页</button>
      <div class="sep"></div>
      <button data-menu="tags">改归属…</button>
      <button data-menu="rename">重命名…</button>
      <button data-menu="merge">合并到其他项目…</button>
      <div class="sep"></div>
      <button data-menu="toggle-status" class="danger">${project.status === 'done' ? '重新打开' : '结项'}</button>`
    floatEl.appendChild(menu)
    placeAt(menu, x, y)
    menu.addEventListener('click', async event => {
      const action = event.target && event.target.getAttribute && event.target.getAttribute('data-menu')
      if (!action) return
      closeFloating()
      if (action === 'open') await loadProject(slug)
      if (action === 'preview') await showProjectPreview(slug)
      if (action === 'tags') showProjectTagDialog(project)
      if (action === 'rename') {
        showPromptDialog({
          title: `重命名「${project.name}」`, value: project.name, hint: '只改台账里的项目名',
          onSave: async value => { await renameProject(slug, value); toast('已重命名') }
        })
      }
      if (action === 'merge') showMergeDialog(project)
      if (action === 'toggle-status') {
        await setProjectStatus(slug, project.status === 'done' ? 'active' : 'done')
        toast(project.status === 'done' ? '已重新打开' : '已结项')
      }
    })
  }

  function openSessionMenu(x, y, sessionId) {
    closeFloating()
    const found = findSession(state.tree, sessionId)
    if (!found) return
    const inProject = Boolean(found.project)
    const inOneOff = found.bucket === 'one_off'
    const menu = document.createElement('div')
    menu.className = 'pl-float pl-menu'
    menu.innerHTML = `
      <button data-smenu="open">打开会话</button>
      <button data-smenu="summary">查看本会话摘要</button>
      <div class="sep"></div>
      <button data-smenu="move">改归属…</button>
      <button data-smenu="rename">重命名…</button>
      ${inProject ? '<button data-smenu="unfile">移出项目（回到待归类）</button>' : ''}
      ${inOneOff ? '<button data-smenu="unoneoff">移出短问答（回到待归类）</button>' : ''}
      ${inProject ? '<button data-smenu="oneoff">标为短问答</button>' : ''}`
    floatEl.appendChild(menu)
    placeAt(menu, x, y)
    menu.addEventListener('click', async event => {
      const action = event.target && event.target.getAttribute && event.target.getAttribute('data-smenu')
      if (!action) return
      closeFloating()
      if (action === 'open') await selectSession(sessionId)
      if (action === 'summary') await showSessionPreview(sessionId)
      if (action === 'move') showAssignDialog(found.session)
      if (action === 'rename') {
        showPromptDialog({
          title: `重命名「${found.session.title}」`, value: found.session.display_name || found.session.title,
          hint: '只改台账里的显示名，不改「对话」页里的原生标题',
          onSave: async value => { await renameSession(sessionId, value); toast('已重命名') }
        })
      }
      if (action === 'unfile' || action === 'unoneoff') await assignSession(sessionId, 'pending', null)
      if (action === 'oneoff') await assignSession(sessionId, 'one_off', null)
    })
  }

  async function showProjectPreview(slug) {
    let detail
    try {
      detail = await ctx.rest(`/project/${encodeURIComponent(slug)}`)
    } catch (error) {
      toast(`读取失败：${(error && error.message) || error}`)
      return
    }
    const parsed = parseReadme(detail.readme)
    const row = Array.from(treeEl.querySelectorAll('[data-project-row]')).find(el => el.getAttribute('data-slug') === slug)
    closeFloating()
    const pop = document.createElement('div')
    pop.className = 'pl-float pl-pop'
    pop.innerHTML = `
      <div class="pl-pop-head">${esc(detail.name)}<span class="pl-pill">${esc(detail.status_label || '')}</span></div>
      <div class="pl-pop-label">最新进展</div>
      <p>${esc(parsed.latest || '（还没有最新进展）')}</p>
      <div class="pl-pop-label">当前阶段</div>
      <p>${esc(parsed.stage || '（还没有当前阶段）')}</p>
      <div class="pl-pop-foot">最后更新 ${esc(parsed.updated || detail.updated_text || '')}<button class="pl-btn" data-pop-open>打开项目页 →</button></div>`
    floatEl.appendChild(pop)
    const rect = row ? row.getBoundingClientRect() : { right: 300, left: 40, top: 120 }
    let left = rect.right + 8
    if (left + 320 > window.innerWidth - 8) left = rect.left - 308
    pop.style.left = Math.max(8, left) + 'px'
    pop.style.top = Math.max(8, Math.min(rect.top, window.innerHeight - 240)) + 'px'
    pop.querySelector('[data-pop-open]').addEventListener('click', () => { closeFloating(); loadProject(slug) })
  }

  async function showSessionPreview(sessionId) {
    let data
    try {
      data = await ctx.rest(`/session/${encodeURIComponent(sessionId)}/summary`)
    } catch (error) {
      toast(`读取失败：${(error && error.message) || error}`)
      return
    }
    const row = Array.from(treeEl.querySelectorAll('[data-session-row]')).find(el => el.getAttribute('data-id') === sessionId)
    closeFloating()
    const pop = document.createElement('div')
    pop.className = 'pl-float pl-pop'
    pop.innerHTML = `
      <div class="pl-pop-head">${esc(data.title || sessionId)}</div>
      <div class="pl-pop-label">本会话摘要</div>
      <p>${esc(data.summary || '（这条会话还没有摘要）')}</p>
      <div class="pl-pop-foot">${data.updated_text ? '更新 ' + esc(data.updated_text) : ''}<button class="pl-btn" data-pop-open>打开会话 →</button></div>`
    floatEl.appendChild(pop)
    const rect = row ? row.getBoundingClientRect() : { right: 300, left: 40, top: 120 }
    let left = rect.right + 8
    if (left + 320 > window.innerWidth - 8) left = rect.left - 308
    pop.style.left = Math.max(8, left) + 'px'
    pop.style.top = Math.max(8, Math.min(rect.top, window.innerHeight - 220)) + 'px'
    pop.querySelector('[data-pop-open]').addEventListener('click', () => { closeFloating(); selectSession(sessionId) })
  }

  function dialogShell(html) {
    closeFloating()
    const backdrop = document.createElement('div')
    backdrop.className = 'pl-backdrop'
    backdrop.innerHTML = `<div class="pl-dialog" role="dialog">${html}</div>`
    backdrop.addEventListener('click', event => {
      if (event.target === backdrop) backdrop.remove()
    })
    floatEl.appendChild(backdrop)
    return backdrop
  }

  function showPromptDialog({ title, value, hint, onSave }) {
    const backdrop = dialogShell(`
      <h3>${esc(title)}</h3>
      ${hint ? `<div class="hint">${esc(hint)}</div>` : ''}
      <input type="text" value="${esc(value || '')}" />
      <div class="pl-dialog-actions">
        <button class="pl-btn" data-cancel>取消</button>
        <button class="pl-btn primary" data-ok>保存</button>
      </div>`)
    const input = backdrop.querySelector('input')
    input.focus()
    input.select()
    const submit = async () => {
      const next = input.value.trim()
      if (!next) return
      backdrop.remove()
      try { await onSave(next) } catch (error) { toast(`保存失败：${(error && error.message) || error}`) }
    }
    backdrop.querySelector('[data-ok]').addEventListener('click', submit)
    backdrop.querySelector('[data-cancel]').addEventListener('click', () => backdrop.remove())
    input.addEventListener('keydown', event => {
      if (event.key === 'Enter') submit()
      if (event.key === 'Escape') backdrop.remove()
    })
  }

  function showAssignDialog(session) {
    const current = session.project || (session.bucket === 'one_off' ? '__oneoff' : '__pending')
    const choices = [
      ...(state.tree.projects || []).map(project => ({ id: project.slug, label: project.name, bucket: 'project', dot: project.status })),
      { id: '__pending', label: '待归类', bucket: 'pending', dot: 'done' },
      { id: '__oneoff', label: '短问答（不建项目）', bucket: 'one_off', dot: 'done' }
    ]
    const backdrop = dialogShell(`
      <h3>把「${esc(session.title)}」移到</h3>
      <div class="hint">移动后会记为手动归属，自动分类不再改它；在 toast 里可以撤销一次。</div>
      <div class="pl-choices">${choices.map(choice => `
        <button class="pl-choice${current === choice.id ? ' on' : ''}" data-choice="${esc(choice.id)}" data-bucket="${esc(choice.bucket)}">
          <span class="pl-dot ${choice.dot === 'done' ? 'done' : ''}"></span><span>${esc(choice.label)}</span>
          <span class="pl-tick">${current === choice.id ? '✓' : ''}</span>
        </button>`).join('')}
      </div>
      <div class="pl-dialog-actions"><button class="pl-btn" data-cancel>取消</button></div>`)
    const cancel = backdrop.querySelector('[data-cancel]')
    if (cancel) cancel.addEventListener('click', () => backdrop.remove())
    backdrop.addEventListener('click', async event => {
      const button = event.target.closest ? event.target.closest('[data-choice]') : null
      if (!button) return
      const bucket = button.getAttribute('data-bucket')
      const id = button.getAttribute('data-choice')
      backdrop.remove()
      await assignSession(session.session_id, bucket, bucket === 'project' ? id : null)
    })
  }

  function showProjectTagDialog(project) {
    const current = (project.tags || [])[0] || ''
    const choices = [{ id: 'work', label: '工作' }, { id: 'life', label: '生活' }]
    const backdrop = dialogShell(`
      <h3>把「${esc(project.name)}」归到</h3>
      <div class="hint">工作 / 生活 是项目标签，不建目录。</div>
      <div class="pl-choices">${choices.map(choice => `
        <button class="pl-choice${current === choice.id ? ' on' : ''}" data-tag="${choice.id}">
          <span>${choice.label}</span><span class="pl-tick">${current === choice.id ? '✓' : ''}</span>
        </button>`).join('')}
      </div>
      <div class="pl-dialog-actions"><button class="pl-btn" data-cancel>取消</button></div>`)
    const cancel = backdrop.querySelector('[data-cancel]')
    if (cancel) cancel.addEventListener('click', () => backdrop.remove())
    backdrop.addEventListener('click', async event => {
      const button = event.target.closest ? event.target.closest('[data-tag]') : null
      if (!button) return
      const tag = button.getAttribute('data-tag')
      backdrop.remove()
      try {
        await setProjectTags(project.slug, [tag])
        toast(tag === 'work' ? '已归到「工作」' : '已归到「生活」')
      } catch (error) {
        toast(`保存失败：${(error && error.message) || error}`)
      }
    })
  }

  function showMergeDialog(project) {
    const targets = (state.tree.projects || []).filter(other => other.slug !== project.slug)
    if (!targets.length) {
      toast('没有其他项目可合并')
      return
    }
    const backdrop = dialogShell(`
      <h3>把「${esc(project.name)}」合并到</h3>
      <div class="hint">会话会移到目标项目（记为手动），原项目标记已结项，不删除。</div>
      <div class="pl-choices">${targets.map(other => `
        <button class="pl-choice" data-choice="${esc(other.slug)}">
          <span class="pl-dot ${other.status === 'done' ? 'done' : ''}"></span><span>${esc(other.name)}</span>
        </button>`).join('')}
      </div>
      <div class="pl-dialog-actions"><button class="pl-btn" data-cancel>取消</button></div>`)
    const cancel = backdrop.querySelector('[data-cancel]')
    if (cancel) cancel.addEventListener('click', () => backdrop.remove())
    backdrop.addEventListener('click', async event => {
      const button = event.target.closest ? event.target.closest('[data-choice]') : null
      if (!button) return
      const into = button.getAttribute('data-choice')
      backdrop.remove()
      try { await mergeProject(project.slug, into) } catch (error) { toast(`合并失败：${(error && error.message) || error}`) }
    })
  }

  function confirmMove(sessionId, target) {
    const found = findSession(state.tree, sessionId)
    if (!found) return
    const session = found.session
    const fromLabel = found.project ? found.project.name : (found.bucket === 'one_off' ? '短问答' : '待归类')
    let toLabel = ''
    let bucket = 'pending'
    let project = null
    if (target.type === 'project') {
      const projectRow = findProject(state.tree, target.slug)
      if (!projectRow) return
      toLabel = projectRow.name
      bucket = 'project'
      project = target.slug
    } else if (target.type === 'one_off') {
      toLabel = '短问答'
      bucket = 'one_off'
    } else {
      toLabel = '待归类'
    }
    if (fromLabel === toLabel) return
    const backdrop = dialogShell(`
      <h3>移动这条会话？</h3>
      <div class="hint">${esc(session.title)}</div>
      <div class="pl-choices"><div class="pl-choice on">${esc(fromLabel)} → ${esc(toLabel)}</div></div>
      <div class="pl-dialog-actions">
        <button class="pl-btn" data-cancel>取消</button>
        <button class="pl-btn primary" data-ok>确认移动</button>
      </div>`)
    backdrop.querySelector('[data-ok]').addEventListener('click', async () => {
      backdrop.remove()
      await assignSession(sessionId, bucket, project)
    })
    backdrop.querySelector('[data-cancel]').addEventListener('click', () => backdrop.remove())
  }

  function toast(message, actionLabel, action) {
    const old = floatEl.querySelector('.pl-toast')
    if (old) old.remove()
    clearTimeout(toastTimer)
    const el = document.createElement('div')
    el.className = 'pl-toast'
    el.innerHTML = `<span>${esc(message)}</span>${actionLabel ? '<button data-toast-act></button>' : ''}`
    if (actionLabel) {
      const button = el.querySelector('[data-toast-act]')
      button.textContent = actionLabel
      button.addEventListener('click', () => {
        el.remove()
        action()
      })
    }
    floatEl.appendChild(el)
    toastTimer = setTimeout(() => el.remove(), actionLabel ? 4200 : 1800)
  }

  /* ── 镜像对话的两个跳转（命令式按钮和 React 岛共用） ── */
  async function backToProject() {
    const slug = state.view.slug
    if (slug) await loadProject(slug)
    else {
      state.view = { type: 'empty' }
      state.detail = null
      schedule()
    }
  }

  async function openInNativeChat() {
    const sessionId = state.chat.sessionId
    if (!sessionId) return
    // openSession 自己会把路由切到这条会话（/…sessionId）；不要再 navigate('/')，
    // 否则会回到「新对话」草稿页。
    try { await host.openSession(sessionId) } catch (error) { toast(`打开失败：${(error && error.message) || error}`) }
  }

  /* ── 事件 ── */
  const onClick = async event => {
    const target = event.target
    if (!target || !target.closest) return

    if (!target.closest('.pl-float')) closeFloating()

    const sessionRow = target.closest('[data-session-row]')
    const actEl = target.closest('[data-act]')
    const act = actEl && actEl.getAttribute('data-act')

    if (act === 'toggle-project') {
      const slug = actEl.getAttribute('data-slug')
      if (state.collapsed.has(slug)) state.collapsed.delete(slug)
      else state.collapsed.add(slug)
      schedule()
      return
    }
    if (act === 'open-project') {
      await loadProject(actEl.getAttribute('data-slug'))
      return
    }
    if (act === 'toggle-all-projects') {
      const projects = (state.tree && state.tree.projects) || []
      const anyExpanded = projects.some(project => !state.collapsed.has(project.slug))
      if (anyExpanded) {
        for (const project of projects) state.collapsed.add(project.slug)
      } else {
        state.collapsed.clear()
      }
      schedule()
      return
    }
    if (act === 'toggle-bucket') {
      const bucket = actEl.getAttribute('data-bucket')
      if (state.hiddenBuckets.has(bucket)) state.hiddenBuckets.delete(bucket)
      else state.hiddenBuckets.add(bucket)
      schedule()
      return
    }
    if (act === 'new-session') {
      try { await host.newChat() } catch {}
      host.navigate('/')
      return
    }
    if (act === 'back-project') {
      await backToProject()
      return
    }
    if (act === 'open-chat-page') {
      await openInNativeChat()
      return
    }
    if (act === 'save-notes') {
      await saveNotes()
      return
    }
    if (act === 'run-backfill') {
      await runBackfill()
      return
    }
    if (act === 'dismiss-backfill') {
      await dismissBackfill()
      return
    }
    if (sessionRow) {
      await selectSession(sessionRow.getAttribute('data-id'))
      return
    }
    const projectRowEl = target.closest('[data-project-row]')
    if (projectRowEl) {
      await loadProject(projectRowEl.getAttribute('data-slug'))
    }
  }

  const onContextMenu = event => {
    const target = event.target
    if (!target || !target.closest) return
    const projectRow = target.closest('[data-project-row]')
    if (projectRow) {
      event.preventDefault()
      openProjectMenu(event.clientX, event.clientY, projectRow.getAttribute('data-slug'))
      return
    }
    const sessionRow = target.closest('[data-session-row]')
    if (sessionRow) {
      event.preventDefault()
      openSessionMenu(event.clientX, event.clientY, sessionRow.getAttribute('data-id'))
      return
    }
    const groupHead = target.closest('[data-drop-bucket]')
    if (groupHead) event.preventDefault()
  }

  const onInput = event => {
    const target = event.target
    if (!target) return
    if (target === searchEl) {
      state.search = target.value
      treeEl.innerHTML = treeHtml()
      return
    }
    const role = target.getAttribute && target.getAttribute('data-role')
    if (role === 'notes') {
      state.notesDirty = true
      const badge = $('[data-role="notes-status"]')
      if (badge) badge.textContent = '未保存'
      clearTimeout(saveNotesTimer)
      saveNotesTimer = setTimeout(() => { if (state.notesDirty) saveNotes({ silent: true }) }, 900)
      return
    }
  }

  const onKeyDown = event => {
    const target = event.target
    if (!target || !target.getAttribute) return
    const role = target.getAttribute('data-role')
    if (role === 'notes' && (event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's') {
      event.preventDefault()
      saveNotes()
    }
  }

  /* —— 拖拽：会话行 → 项目行 / 待归类 / 短问答 —— */
  const onDragStart = event => {
    const row = event.target && event.target.closest && event.target.closest('[data-session-row]')
    if (!row) return
    dragSessionId = row.getAttribute('data-id')
    try { event.dataTransfer.setData('text/plain', dragSessionId) } catch {}
    event.dataTransfer.effectAllowed = 'move'
  }
  const clearDropTargets = () => root.querySelectorAll('.drop-target').forEach(el => el.classList.remove('drop-target'))
  const onDragOver = event => {
    if (!dragSessionId) return
    const target = event.target.closest && (event.target.closest('[data-drop-project]') || event.target.closest('[data-drop-bucket]'))
    if (!target) return
    event.preventDefault()
    clearDropTargets()
    target.classList.add('drop-target')
  }
  const onDrop = event => {
    if (!dragSessionId) return
    const targetEl = event.target.closest && (event.target.closest('[data-drop-project]') || event.target.closest('[data-drop-bucket]'))
    if (!targetEl) return
    event.preventDefault()
    clearDropTargets()
    const id = dragSessionId
    dragSessionId = null
    const projectSlug = targetEl.getAttribute('data-drop-project')
    if (projectSlug) confirmMove(id, { type: 'project', slug: projectSlug })
    else {
      const bucket = targetEl.getAttribute('data-drop-bucket')
      if (bucket === 'one_off') confirmMove(id, { type: 'one_off' })
      else confirmMove(id, { type: 'pending' })
    }
  }
  const onDragEnd = () => {
    dragSessionId = null
    clearDropTargets()
  }

  /* —— 拖动改树宽 —— */
  const resizeHandle = $('[data-role="resize"]')
  let resizing = null
  const onResizeDown = event => {
    resizing = { startX: event.clientX, startWidth: treeCol.getBoundingClientRect().width }
    event.preventDefault()
  }
  const onResizeMove = event => {
    if (!resizing) return
    const next = Math.min(MAX_TREE_WIDTH, Math.max(MIN_TREE_WIDTH, resizing.startWidth + (event.clientX - resizing.startX)))
    state.treeWidth = Math.round(next)
    treeCol.style.width = `${state.treeWidth}px`
    if (state.view.type === 'chat') publishChat()
  }
  const onResizeUp = () => {
    if (!resizing) return
    resizing = null
    ctx.storage.set('treeWidth', state.treeWidth)
  }

  root.addEventListener('click', onClick)
  root.addEventListener('contextmenu', onContextMenu)
  root.addEventListener('input', onInput)
  root.addEventListener('keydown', onKeyDown)
  root.addEventListener('dragstart', onDragStart)
  root.addEventListener('dragover', onDragOver)
  root.addEventListener('drop', onDrop)
  root.addEventListener('dragend', onDragEnd)
  resizeHandle.addEventListener('mousedown', onResizeDown)
  window.addEventListener('mousemove', onResizeMove)
  window.addEventListener('mouseup', onResizeUp)

  /* —— 网关事件（镜像对话的回复流） —— */
  const disposers = [
    ctx.onEvent('message.start', onGatewayEvent),
    ctx.onEvent('message.delta', onGatewayEvent),
    ctx.onEvent('message.complete', onGatewayEvent)
  ]

  /* —— 初次加载 + 定时刷新 —— */
  chatBridge = {
    send: text => sendChat(text),
    back: () => backToProject(),
    open: () => openInNativeChat()
  }
  loadTree()
  loadBackfill().then(() => {
    if (!disposed && state.backfill && state.backfill.running) startBackfillPoll()
  })
  const timer = setInterval(() => {
    if (document.visibilityState === 'visible' && state.view.type !== 'chat' && !state.notesDirty) loadTree()
  }, 15000)

  return function dispose() {
    disposed = true
    chatBridge = null
    chatVmAtom.set(null)
    clearInterval(timer)
    clearInterval(state.backfillPoll)
    state.backfillPoll = 0
    clearTimeout(toastTimer)
    clearTimeout(saveNotesTimer)
    if (frame) cancelAnimationFrame(frame)
    root.removeEventListener('click', onClick)
    root.removeEventListener('contextmenu', onContextMenu)
    root.removeEventListener('input', onInput)
    root.removeEventListener('keydown', onKeyDown)
    root.removeEventListener('dragstart', onDragStart)
    root.removeEventListener('dragover', onDragOver)
    root.removeEventListener('drop', onDrop)
    root.removeEventListener('dragend', onDragEnd)
    resizeHandle.removeEventListener('mousedown', onResizeDown)
    window.removeEventListener('mousemove', onResizeMove)
    window.removeEventListener('mouseup', onResizeUp)
    for (const disposeEvent of disposers) {
      try { disposeEvent() } catch {}
    }
    root.innerHTML = ''
  }
}

/* ───────────────────────── React 壳 + 插件注册 ───────────────────────── */

let activeCtx = null

/* 镜像对话视图：订阅 chatVmAtom（mountLedger 每次 render 写），画在右栏上层。
   消息正文用 SDK 的 MessageTextContent —— 和「对话」页同一个 Markdown 渲染器。 */
function MirrorChatView() {
  const vm = useValue(chatVmAtom)
  const [draft, setDraft] = useState('')
  const msgsRef = useRef(null)
  const stickRef = useRef(true)
  const sessionRef = useRef('')

  const sessionId = vm ? vm.sessionId : ''
  useEffect(() => {
    if (!sessionId || sessionRef.current === sessionId) return
    sessionRef.current = sessionId
    stickRef.current = true
    setDraft('')
  }, [sessionId])

  useEffect(() => {
    const box = msgsRef.current
    if (box && stickRef.current) box.scrollTop = box.scrollHeight
  }, [vm])

  if (!vm) return null

  const submit = () => {
    const text = draft.trim()
    if (!text || vm.busy || !chatBridge) return
    setDraft('')
    const result = chatBridge.send(text)
    if (result && typeof result.then === 'function') {
      result.then(ok => { if (ok === false) setDraft(text) })
    }
  }

  const onKeyDown = event => {
    if (event.key !== 'Enter' || event.shiftKey) return
    if (event.nativeEvent && (event.nativeEvent.isComposing || event.keyCode === 229)) return
    event.preventDefault()
    submit()
  }

  const onScroll = () => {
    const box = msgsRef.current
    if (!box) return
    stickRef.current = box.scrollHeight - box.scrollTop - box.clientHeight < 120
  }

  const assistantBody = (text, key) =>
    jsx(
      'div',
      {
        className: 'pl-msg-body pl-msg-md',
        'data-slot': 'aui_assistant-message-content',
        children: jsx(MessageTextContent, { media: false, text })
      },
      key
    )

  const rows = []
  if (vm.loading) rows.push(jsx('div', { className: 'pl-search-note', children: '读取历史消息…' }, 'loading'))
  vm.messages.forEach((message, index) => {
    rows.push(
      jsxs(
        'div',
        {
          className: `pl-msg ${message.role}`,
          children: [
            jsx('div', { className: 'pl-msg-role', children: message.role === 'user' ? '你' : 'Hermes' }, 'role'),
            message.role === 'user'
              ? jsx('div', { className: 'pl-msg-body', children: message.text }, 'body')
              : assistantBody(message.text, 'body')
          ]
        },
        `m${index}`
      )
    )
  })
  if (vm.pending) {
    rows.push(
      jsxs(
        'div',
        {
          className: 'pl-msg assistant pending',
          children: [
            jsx('div', { className: 'pl-msg-role', children: 'Hermes' }, 'role'),
            vm.pending.text
              ? assistantBody(vm.pending.text, 'body')
              : jsx('div', { className: 'pl-msg-body', children: '…' }, 'body')
          ]
        },
        'pending'
      )
    )
  }
  if (!vm.loading && !vm.messages.length && !vm.pending) {
    rows.push(jsx('div', { className: 'pl-search-note', children: '这条会话还没有消息。' }, 'empty'))
  }
  if (vm.error) rows.push(jsx('div', { className: 'pl-msg-err', children: vm.error }, 'err'))

  return jsxs('div', {
    className: 'pl-chat pl-chat-react',
    style: { left: `${vm.left || 0}px` },
    children: [
      jsxs('div', {
        className: 'pl-chat-head',
        children: [
          jsx('button', { type: 'button', className: 'pl-linkbtn', onClick: () => chatBridge && chatBridge.back(), children: '← 返回项目页' }),
          jsxs('div', {
            style: { minWidth: 0 },
            children: [
              jsx('div', { className: 'pl-chat-title', children: vm.title || '' }),
              jsx('div', {
                className: 'pl-chat-meta',
                children: '同一条会话 · 与「对话」页镜像' + (vm.projectName ? ' · ' + vm.projectName : '')
              })
            ]
          }),
          jsx('span', { className: 'pl-spacer' }),
          jsx('button', { type: 'button', className: 'pl-linkbtn', onClick: () => chatBridge && chatBridge.open(), children: '在「对话」中打开 ↗' })
        ]
      }),
      jsx('div', { className: 'pl-msgs', 'data-role': 'msgs', ref: msgsRef, onScroll, children: rows }),
      jsxs('div', {
        className: 'pl-composer',
        children: [
          jsx('textarea', {
            'data-role': 'chat-input',
            rows: 1,
            placeholder: '继续这条会话…（Enter 发送，Shift+Enter 换行）',
            value: draft,
            onChange: event => setDraft(event.target.value),
            onKeyDown
          }),
          jsx('button', {
            type: 'button',
            className: 'pl-btn primary',
            disabled: vm.busy,
            onClick: submit,
            children: vm.busy ? '…' : '发送'
          })
        ]
      })
    ]
  })
}

function LedgerPage() {
  const hostRef = useRef(null)
  useEffect(() => {
    if (!hostRef.current || !activeCtx) return undefined
    return mountLedger(hostRef.current, activeCtx)
  }, [])
  return jsxs('div', {
    style: { position: 'relative', height: '100%', minHeight: 0, width: '100%', display: 'flex' },
    children: [
      jsx('div', { ref: hostRef, style: { flex: '1 1 auto', minWidth: 0, minHeight: 0, height: '100%', display: 'flex' } }),
      jsx(MirrorChatView, {})
    ]
  })
}

export default {
  id: 'project-ledger',
  name: 'Project Ledger',
  description: '把 Hermes 会话整理成项目台账：项目树、项目详情、镜像对话。',
  register(ctx) {
    activeCtx = ctx
    ctx.registerMany([
      {
        id: 'page',
        area: ROUTES_AREA,
        title: '项目',
        data: { path: ROUTE },
        render: () => jsx(LedgerPage, {})
      },
      {
        id: 'nav',
        area: SIDEBAR_NAV_AREA,
        order: 60,
        data: { codicon: NAV_CODICON, label: '项目', path: ROUTE }
      }
    ])
  }
}
