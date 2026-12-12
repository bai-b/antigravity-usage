(() => {
  const key = "__agyUsageStatus";
  if (window[key]?.version === 110) return;
  window[key]?.remove();
  const state = window[key] = { version: 110, request: null, needDashboard: false };
  const projectEvents = new AbortController();
  const sidebarSelector = '[role="navigation"][aria-label="Sidebar"], nav[aria-label="Sidebar"]';
  let dropSidebar;
  let dropTimer;
  let addingProject = false;
  function resetDrop() {
    clearTimeout(dropTimer);
    dropSidebar?.removeAttribute("data-agy-folder-drop");
    dropSidebar = undefined;
  }
  function projectService(element) {
    let fiber = element?.[Object.keys(element).find(key => key.startsWith("__reactFiber$"))];
    for (; fiber; fiber = fiber.return) {
      const service = fiber.memoizedProps?.value?.core?.projectManagementService;
      if (typeof service?.createProject === "function" && typeof service?.resolveFolderOrThrow === "function"
          && typeof service.lsClient?.statUri === "function") return service;
    }
  }
  function projectNotice(message) {
    if (projectEvents.signal.aborted) return;
    const note = document.createElement("p");
    note.className = "agy-usage-toast";
    note.dataset.agyProjectNotice = "";
    note.setAttribute("role", "status");
    note.textContent = message;
    document.querySelector("[data-agy-project-notice]")?.remove();
    document.body.append(note);
    setTimeout(() => note.remove(), 3400);
  }
  function revealProject(name, deadline = performance.now() + 1600) {
    if (projectEvents.signal.aborted) return;
    const button = [...document.querySelectorAll('[data-testid="project-header"]')]
      .find(control => control.dataset.projectLabel === name);
    if (button) {
      if (button.getAttribute("aria-expanded") === "false") button.click();
      button.scrollIntoView({block:"nearest"});
    } else if (performance.now() < deadline) {
      setTimeout(() => revealProject(name, deadline), 120);
    }
  }
  function folderKey(uri) {
    try { return decodeURIComponent(new URL(uri).pathname).replace(/\/+$/, "").toLowerCase(); }
    catch { return ""; }
  }
  async function addDroppedProjects(service, paths) {
    const known = (service.projectsStateProvider?.getState?.() || []).map(item => item.project).filter(Boolean);
    const results = [];
    for (const path of new Set(paths)) {
      const local = path.replaceAll("\\", "/");
      if (!/^[A-Z]:\/[^:\x00-\x1f]*$/i.test(local)) continue;
      const uri = "file:///" + local.split("/").map((part, i) => i ? encodeURIComponent(part) : part).join("/");
      const key = folderKey(uri);
      if (!key) continue;
      let resolved;
      try {
        const stat = await service.lsClient.statUri({uri});
        if (stat?.fileType !== 2) continue;
        resolved = await service.resolveFolderOrThrow(uri);
      }
      catch { continue; }
      if (projectEvents.signal.aborted) break;
      const duplicate = known.find(project => project.projectResources?.resources?.some(({type}) =>
        folderKey(type?.case === "folderUri" ? type.value : type?.value?.folderUri) === key));
      if (duplicate) {
        if (duplicate.archived) projectNotice("项目已归档，可在项目列表中恢复");
        else results.push(duplicate.name);
        continue;
      }
      const base = local.replace(/\/+$/, "").split("/").at(-1);
      let name = base;
      let i = 2;
      while (known.some(project => project.name === name)) name = `${base} (${i++})`;
      let type = {case:"folderUri", value:uri};
      if (resolved?.type === 1) {
        let defaultBranch = "";
        try {
          const repos = await service.getRepoInfos?.([uri]);
          const branches = repos?.[0]?.branches || [];
          defaultBranch = branches.find(branch => branch.current)?.name
            || ["main", "master"].find(name => branches.some(branch => branch.name === name)) || "";
        } catch {}
        type = {case:"gitFolder", value:{folderUri:uri,defaultBranch}};
      }
      const project = {id:crypto.randomUUID(), name, isWorkspaceOnly:false,
        projectResources:{resources:[{type}]}, settings:{fileAccessPolicy:0, internetPolicy:0, autoExecutionPolicy:0}};
      try {
        await service.createProject(project);
        if (!service.projectsStateProvider?.getState?.()?.some(item => item.project?.id === project.id)) {
          service.addPlaceholderProject?.(project);
        }
      } catch {
        projectNotice("暂时无法创建项目，请使用侧栏的添加项目按钮");
        return;
      }
      known.push(project);
      results.push(name);
    }
    if (projectEvents.signal.aborted) return;
    if (results.length) {
      revealProject(results[0]);
      projectNotice(results.length === 1 ? "已打开项目 · " + results[0] : `已处理 ${results.length} 个项目`);
    } else if (!document.querySelector("[data-agy-project-notice]")) {
      projectNotice("请拖入本机文件夹");
    }
  }
  function canAcceptDrop(event) {
    return event.isTrusted && !addingProject && window.sshRemote?.kind !== "ssh" &&
      Array.from(event.dataTransfer?.types || []).includes("Files") &&
      typeof window.electronNative?.getPathForFile === "function" && event.target.closest?.(sidebarSelector);
  }
  document.addEventListener("dragover", event => {
    const sidebar = canAcceptDrop(event);
    if (!sidebar) { resetDrop(); return; }
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
    if (dropSidebar !== sidebar) resetDrop();
    dropSidebar = sidebar;
    sidebar.setAttribute("data-agy-folder-drop", "");
    clearTimeout(dropTimer);
    dropTimer = setTimeout(resetDrop, 180);
  }, {capture:true, signal:projectEvents.signal});
  document.addEventListener("drop", async event => {
    resetDrop();
    const sidebar = canAcceptDrop(event);
    if (!sidebar) return;
    event.preventDefault();
    event.stopPropagation();
    const service = projectService(sidebar.querySelector('[data-testid="sidebar-add-project-button"]'));
    if (!service) { projectNotice("当前窗口无法拖入项目，请使用添加项目按钮"); return; }
    addingProject = true;
    try {
      const paths = [...event.dataTransfer.files].slice(0, 12).map(file => window.electronNative.getPathForFile(file))
        .filter(path => typeof path === "string" && path.length > 0 && path.length <= 4096);
      await addDroppedProjects(service, paths);
    }
    catch { projectNotice("无法读取拖入的文件夹"); }
    finally { addingProject = false; }
  }, {capture:true, signal:projectEvents.signal});
  const displayDefaults = {remember:true, view:"daily", chart:"heat", metric:"total", icons:false, titleUnread:false};
  state.display = {...displayDefaults};
  let displayChanges;
  let displaySerial = 0;
  let unreadCount = 0;
  let titlePrefix = "";
  function paintUnreadTitle() {
    const title = document.title;
    const original = titlePrefix && title.startsWith(titlePrefix) ? title.slice(titlePrefix.length) : title;
    titlePrefix = state.display.titleUnread && unreadCount && (document.hidden || !document.hasFocus())
      ? `(${unreadCount}) ` : "";
    if (title !== titlePrefix + original) document.title = titlePrefix + original;
  }
  window.addEventListener("focus", paintUnreadTitle);
  window.addEventListener("blur", paintUnreadTitle);
  document.addEventListener("visibilitychange", paintUnreadTitle);
  state.setDisplay = patch => {
    Object.assign(state.display, patch);
    displayChanges = {id: ++displaySerial, patch: {...displayChanges?.patch, ...patch}};
    state.displayNotice?.("");
    paintUnreadTitle();
    for (const slot of bars.values()) slot.usage.layout();
  };
  const dashboardCache = new Map();
  const bars = new Map();
  const launchers = new Map();
  const viewedCompletions = new Map();
  const completionStorageKey = "agy-usage:completion-receipts";
  let completionBaseline = Date.now() / 1000;
  function saveCompletionReceipts() {
    try {
      sessionStorage.setItem(completionStorageKey, JSON.stringify({
        baseline:completionBaseline, viewed:[...viewedCompletions]
      }));
    } catch {}
  }
  try {
    const saved = JSON.parse(sessionStorage.getItem(completionStorageKey));
    if (Number.isFinite(saved?.baseline)) {
      completionBaseline = Math.min(completionBaseline, saved.baseline);
      if (Array.isArray(saved.viewed)) {
        for (const pair of saved.viewed.slice(-512)) {
          if (Array.isArray(pair) && typeof pair[0] === "string" && typeof pair[1] === "string") {
            viewedCompletions.set(pair[0], pair[1]);
          }
        }
      }
    }
  } catch {}
  saveCompletionReceipts();
  const selector = '[data-testid="agent-input-box"]';
  const attr = "data-agy-usage-status";
  const launcherAttr = "data-agy-usage-launcher";
  let overlay;

  function claimOverlay(owner, close, fixed = false) {
    if (state.dismiss) return false;
    if (overlay?.owner === owner) {
      overlay.fixed ||= fixed;
      return true;
    }
    if (overlay?.fixed && !fixed) return false;
    overlay?.close();
    overlay = {owner, close, fixed};
    return true;
  }

  function releaseOverlay(owner) {
    if (overlay?.owner === owner) overlay = undefined;
  }
  const number = new Intl.NumberFormat("zh-CN");
  const money = new Intl.NumberFormat("zh-CN", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const value = (v, suffix = "") => v == null ? "—" : number.format(v) + suffix;
  const compact = new Intl.NumberFormat("en", {notation: "compact", maximumFractionDigits: 1});
  const capacity = tokens => tokens % 1000 === 0 ? compact.format(tokens)
    : tokens >= 1024 ** 2 && tokens % (1024 ** 2) === 0 ? tokens / (1024 ** 2) + "M"
    : tokens >= 1024 && tokens % 1024 === 0 ? tokens / 1024 + "K" : compact.format(tokens);
  const time = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit"
  });

  function inputs() {
    return [...document.querySelectorAll(selector)].filter(element => element.getClientRects().length);
  }

  function conversation(input) {
    const own = input.closest("[data-cascade-id]");
    if (own) return own.getAttribute("data-cascade-id") || "";
    // Side Question 面板的输入框是「面板会话视图」的兄弟节点，祖先链上没有 cascade id，
    // 只能回退到面板内部取，否则侧边栏会话永远匹配不到读数（显示「会话 — / Token —」）。
    const panel = input.closest('[data-side-panel-body], [data-testid="side-question-tab-content"]');
    const view = panel && (panel.querySelector('[data-testid="side-question-tab-conversation"][data-cascade-id]')
      || panel.querySelector("[data-cascade-id]"));
    return view?.getAttribute("data-cascade-id") || "";
  }

  const currentConversation = () => /^\/c\/([^/]+)/.exec(location.pathname)?.[1] || "";
  const inSideQuestion = input => Boolean(input.closest('[data-testid="side-question-tab-content"], [data-side-panel-body]'));

  function modelTrigger(input) {
    return input.querySelector('[data-testid="model-selector-trigger"]');
  }

  function modelParts(trigger) {
    return [...(trigger?.children || [])].filter(part => part instanceof HTMLElement
      && !part.matches('[hidden], [aria-hidden="true"], [data-icon], .google-symbols')
      && part.textContent.trim());
  }

  function model(input) {
    const trigger = modelTrigger(input);
    const label = modelParts(trigger).map(part => part.textContent.trim()).join(" ");
    const mode = trigger?.dataset.contextWindow;
    const suffix = mode ? " · " + mode : "";
    const name = mode && label.endsWith(suffix) ? label.slice(0, -suffix.length) : label;
    return /^(No Model Selected|未选择模型|未选模型)$/i.test(name) ? "" : name;
  }

  function style(element, properties) {
    Object.assign(element.style, properties);
  }

  for (const stale of document.querySelectorAll("style[data-agy-usage-style]")) stale.remove();
  const styles = document.createElement("style");
  styles.setAttribute("data-agy-usage-style", "");
  styles.textContent = `
    [data-agy-usage-dashboard]::backdrop {background:var(--agy-usage-scrim)}
    .agy-usage-header-pill[data-low-quota] {background:var(--agy-usage-warn-soft);color:var(--agy-usage-warn)}
    [data-agy-folder-drop] {outline:2px dashed var(--agy-usage-accent);outline-offset:-4px;border-radius:var(--agy-usage-radius-card)}
    [data-agy-folder-drop] [data-testid="sidebar-add-project-button"] {background:var(--agy-usage-accent-soft);color:var(--agy-usage-accent)}
    [data-agy-usage-slot] {min-inline-size:0;align-self:stretch}
    .agy-composer-footer:has(> [data-agy-usage-slot]) {display:grid;column-gap:0;grid-template-columns:minmax(0,auto) minmax(0,1fr) max-content;grid-template-areas:"native usage actions"}
    .agy-composer-footer:has(> [data-agy-usage-slot]) > :first-child {grid-area:native}
    .agy-composer-footer:has(> [data-agy-usage-slot]) > :last-child {grid-area:actions}
    .agy-composer-footer > [data-agy-usage-slot] {grid-area:usage;align-self:center}
    .agy-composer-footer:has(> [data-agy-usage-slot][data-layout="summary"]) {grid-template-columns:minmax(0,1fr) max-content max-content}
    [data-agy-usage-status] {--agy-reading-gap:6px;display:flex;align-items:center;justify-content:space-evenly;min-block-size:22px;white-space:nowrap;overflow:clip;color:var(--agy-usage-dim);font-size:11.5px;font-weight:400;line-height:16px;font-variant-numeric:tabular-nums}
    [data-agy-usage-slot][data-side-question] [data-agy-usage-status] {--agy-reading-gap:4px}
    [data-agy-usage-slot][data-layout="summary"] [data-agy-usage-status] {padding-inline:var(--agy-reading-gap)}
    [data-agy-usage-status] button {font:inherit;color:inherit;text-align:start;border:0;background:none;padding:2px 4px;border-radius:var(--agy-usage-radius-sm);cursor:pointer}
    [data-agy-usage-status] .agy-usage-pill {display:inline-flex;align-items:center;gap:4px;flex:none;min-inline-size:0}
    [data-agy-usage-status] .agy-usage-icon {display:grid;place-items:center;flex:none}
    [data-agy-usage-status] .agy-usage-reading {flex:none}
    [data-agy-usage-status][data-icons] .agy-usage-reading {display:none}
    [data-agy-usage-status] .agy-usage-summary {padding-inline:6px}
    [data-agy-usage-status] .agy-usage-pill[hidden] {display:none}
    .agy-composer-footer:has(> [data-agy-usage-slot]) [data-testid="model-selector-trigger"] > span:not([aria-hidden="true"],[data-icon],.google-symbols) {white-space:nowrap;overflow-x:clip;overflow-y:visible;text-overflow:ellipsis}
    [data-agy-usage-launcher], .agy-usage-header-pill {display:inline-flex;align-items:center;gap:5px;flex:none;height:28px;padding:0 8px;border:0;border-radius:var(--agy-usage-radius-control);background:none;color:var(--agy-usage-dim);cursor:pointer;font:inherit;font-size:12px;font-variant-numeric:tabular-nums;white-space:nowrap;-webkit-app-region:no-drag}
    [data-agy-usage-launcher] {color:var(--agy-usage-ink);font-size:12.5px;font-weight:590;padding-inline:9px}
    :is([data-agy-usage-status] button,[data-agy-usage-launcher],.agy-usage-header-pill):hover {background:var(--agy-usage-hover);color:var(--agy-usage-ink)}
    :is([data-agy-usage-status] button,[data-agy-usage-launcher],.agy-usage-header-pill):focus-visible {outline:2px solid var(--agy-usage-accent);outline-offset:-2px}
    [data-agy-model-compare] {display:grid;place-items:center;align-self:center;flex:none;inline-size:26px;block-size:26px;
      border:0;border-radius:var(--agy-usage-radius-sm);background:transparent;color:var(--agy-usage-dim);cursor:pointer}
    [data-agy-model-compare]:hover {background:var(--agy-usage-hover);color:var(--agy-usage-ink)}
    [data-agy-model-compare]:focus-visible {outline:2px solid var(--agy-usage-accent);outline-offset:-2px}
    .agy-usage-header-pill.agy-usage-task {font-weight:600}
    .agy-usage-task[data-measured] {--agy-meter:var(--agy-usage-accent);--agy-task-surface:var(--agy-usage-accent-soft);color:var(--agy-meter);background:var(--agy-task-surface)}
    .agy-usage-task[data-complete] {--agy-meter:var(--agy-usage-good);--agy-task-surface:var(--agy-usage-good-soft)}
    .agy-usage-task[data-measured]:hover {color:var(--agy-meter);background:color-mix(in oklab,var(--agy-meter) 10%,var(--agy-task-surface))}
    .agy-usage-ring {display:inline-block;width:12px;height:12px;flex:none;border-radius:50%;background:conic-gradient(var(--agy-meter,var(--agy-usage-accent)) var(--agy-usage-fraction,0%),var(--agy-usage-track) 0);mask-image:radial-gradient(transparent 42%,black 48%)}
    .agy-usage-ring[data-warning], [data-agy-usage-popup] progress[data-tone="warn"] {--agy-meter:var(--agy-usage-warn)}
    [data-agy-usage-popup] progress[data-tone="good"] {--agy-meter:var(--agy-usage-good)}
    @media (forced-colors: active) {
      .agy-usage-ring {forced-color-adjust:none;background:conic-gradient(CanvasText var(--agy-usage-fraction,0%),GrayText 0)}
    }
    .agy-usage-launcher-icon {height:12px;display:flex;align-items:end;gap:2px;color:var(--agy-usage-dim)}
    .agy-usage-launcher-icon i {width:2px;border-radius:1px;background:currentColor}
    .agy-usage-launcher-icon i:nth-child(1) {height:5px}
    .agy-usage-launcher-icon i:nth-child(2) {height:8px}
    .agy-usage-launcher-icon i:nth-child(3) {height:11px}
    [data-agy-usage-popup] {position:fixed;inset:auto;margin:0;padding:12px 14px;width:300px;max-width:calc(100vw - 24px);border:1px solid var(--agy-usage-line);border-radius:var(--agy-usage-radius-menu);background:var(--agy-usage-panel);color:var(--agy-usage-ink);box-shadow:var(--agy-usage-shadow);font:12.5px/1.45 var(--agy-usage-font);font-variant-numeric:tabular-nums;z-index:100}
    [data-agy-usage-popup] header {display:flex;justify-content:space-between;align-items:center;gap:12px;padding-block-end:8px;margin-block-end:8px;border-block-end:1px solid var(--agy-usage-line);font-weight:600;letter-spacing:-0.002em}
    [data-agy-usage-popup] dl {display:grid;grid-template-columns:minmax(0,1fr) auto;gap:8px 14px;margin:10px 0 0}
    [data-agy-usage-popup] dt {color:var(--agy-usage-dim);overflow-wrap:anywhere}
    [data-agy-usage-popup] .agy-usage-popup-action {margin-block-start:8px;min-height:28px;padding:3px 8px;
      border:1px solid var(--agy-usage-line);border-radius:var(--agy-usage-radius-control);background:var(--agy-usage-panel);
      color:var(--agy-usage-ink);font:inherit;cursor:pointer}
    [data-agy-usage-popup] .agy-usage-popup-action:hover {background:var(--agy-usage-hover)}
    [data-agy-usage-popup] .agy-usage-popup-action:focus-visible {outline:2px solid var(--agy-usage-accent)}
    [data-agy-usage-popup] dd {margin:0;text-align:right;max-width:170px;overflow-wrap:anywhere}
    [data-agy-usage-status], [data-agy-usage-launcher], .agy-usage-header-pill {font-family:var(--agy-usage-font)}
    [data-agy-usage-popup] progress {display:block;width:100%;height:5px;margin:10px 0;accent-color:var(--agy-meter,var(--agy-usage-accent))}
    [data-agy-usage-popup] progress::-webkit-progress-bar {background:var(--agy-usage-track);border-radius:4px}
    [data-agy-usage-popup] progress::-webkit-progress-value {background:var(--agy-meter,var(--agy-usage-accent));border-radius:4px}
    [data-agy-usage-popup] small {display:block;color:var(--agy-usage-dim);margin-top:10px;font:inherit;font-size:11px}
    [data-agy-usage-popup] details {margin-top:8px}
    [data-agy-usage-popup] summary {cursor:pointer;color:var(--agy-usage-ink)}
    [data-agy-usage-popup] ol {padding-inline-start:20px;max-height:170px;overflow:auto;margin:6px 0}
    [data-agy-usage-popup] li[data-done] {color:var(--agy-usage-dim)}
    [data-agy-usage-popup][data-agy-token-detail] {box-sizing:border-box;width:340px;max-block-size:calc(100dvh - 24px);
      overflow:auto;overscroll-behavior:contain;padding:14px;border-radius:var(--agy-usage-radius-card)}
    [data-agy-token-detail] .agy-token-heading {display:flex;align-items:center;gap:8px;margin:0 0 12px;
      font-size:13px;font-weight:600;line-height:20px}
    [data-agy-token-detail] .agy-token-heading svg {color:var(--agy-usage-dim);flex:none}
    [data-agy-token-detail] .agy-token-metrics {display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px 16px;
      margin:0;padding-block-end:12px;border-block-end:1px solid var(--agy-usage-line)}
    [data-agy-token-detail] .agy-token-metrics > div {min-inline-size:0}
    [data-agy-token-detail] .agy-token-metrics dd {margin-block-start:4px;text-align:start;max-width:none;
      font-size:clamp(18px,5vw,24px);font-weight:600;line-height:1.2}
    [data-agy-token-detail] .agy-token-metrics dd span {font-size:12px;font-weight:400;color:var(--agy-usage-dim)}
    [data-agy-token-detail] .agy-token-breakdown {margin:12px 0 0}
    [data-agy-token-detail] .agy-token-breakdown figcaption {font-weight:600}
    [data-agy-token-detail] .agy-token-stack {display:flex;block-size:6px;overflow:clip;border-radius:3px;margin-block:10px}
    [data-agy-token-detail] .agy-token-stack > span {min-inline-size:0;background:var(--agy-token-series)}
    [data-agy-token-detail] [data-series="uncached"] {--agy-token-series:var(--agy-usage-track)}
    [data-agy-token-detail] [data-series="cached"] {--agy-token-series:var(--agy-usage-accent)}
    [data-agy-token-detail] [data-series="written"] {--agy-token-series:var(--agy-usage-control)}
    [data-agy-token-detail] [data-series="output"] {--agy-token-series:var(--agy-usage-dim)}
    [data-agy-token-detail] .agy-token-breakdown dl {gap:6px 12px;margin-block-start:8px}
    [data-agy-token-detail] .agy-token-breakdown dt {display:flex;align-items:center;gap:8px}
    [data-agy-token-detail] .agy-token-breakdown dt::before {content:"";flex:none;inline-size:8px;block-size:8px;
      border-radius:2px;background:var(--agy-token-series)}
    @media (forced-colors: active) {
      [data-agy-token-detail] .agy-token-stack, [data-agy-token-detail] .agy-token-breakdown dt::before {display:none}
    }
    .agy-usage-throughput {margin:12px 0 0;padding-top:8px;border-top:1px solid var(--agy-usage-line)}
    .agy-usage-throughput figcaption {display:flex;justify-content:space-between;gap:8px;color:var(--agy-usage-dim)}
    .agy-usage-throughput > div {display:grid;grid-auto-flow:column;grid-auto-columns:1fr;align-items:end;gap:3px;height:32px;margin-top:6px}
    .agy-usage-throughput i {border-radius:3px 3px 0 0;min-height:2px;background:var(--agy-usage-accent);opacity:.6}
    .agy-usage-throughput i:last-child {opacity:1}
    [data-agy-usage-sidebar] {margin-inline:8px;flex:none;font-family:var(--agy-usage-font);font-size:13px;line-height:1.38;-webkit-font-smoothing:antialiased;
      --agy-side-muted:var(--agy-usage-dim);
      --agy-side-hover:var(--agy-usage-hover);
      --agy-side-title:var(--agy-usage-ink)}
    [data-agy-usage-sidebar] [hidden] {display:none !important}
    [data-agy-usage-sidebar][data-in-scroll] + :has([data-testid="conversation-list-sidebar"]) {min-block-size:min(16rem,50dvh)}
    [data-agy-usage-sidebar] section + section {margin-block-start:4px}
    [data-agy-usage-sidebar] .agy-side-heading {display:flex;align-items:center;gap:4px;padding-inline-end:4px;font-size:11px;font-weight:600;letter-spacing:.01em;color:var(--agy-usage-faint)}
    [data-agy-usage-sidebar] button {font:inherit;border-radius:6px;color:var(--agy-side-muted);cursor:pointer}
    [data-agy-usage-sidebar] :is(button,a,select):focus-visible {outline:2px solid var(--agy-usage-accent);outline-offset:-2px}
    [data-agy-usage-sidebar] .agy-side-toggle {display:flex;align-items:center;gap:8px;flex:1;min-inline-size:0;
      min-block-size:28px;padding:3px 8px;text-align:start;font-size:12.5px}
    [data-agy-usage-sidebar] .agy-side-toggle > :first-child {overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    [data-agy-usage-sidebar] .agy-side-toggle::after {content:"";inline-size:5px;block-size:5px;border:solid currentColor;
      border-width:1px 1px 0 0;transform:rotate(45deg);margin-inline:1px;flex:none}
    [data-agy-usage-sidebar] .agy-side-toggle[aria-expanded="true"]::after {transform:rotate(135deg)}
    [data-agy-usage-sidebar] .agy-side-count {font-size:11px;font-variant-numeric:tabular-nums}
    [data-agy-usage-sidebar] .agy-side-count:empty {display:none}
    [data-agy-usage-sidebar] :is(.agy-side-options,.agy-side-pin) {display:grid;place-items:center;inline-size:24px;block-size:24px;
      flex:none;font-size:16px;line-height:1}
    [data-agy-usage-sidebar] .agy-side-options:has(+ :popover-open) {background:var(--agy-side-hover)}
    [data-agy-usage-sidebar] .agy-side-body {display:grid;grid-template-columns:minmax(0,1fr);gap:2px;padding-block:2px}
    [data-agy-usage-sidebar] .agy-side-row {position:relative;display:flex;align-items:center;gap:6px;padding-inline:30px 6px;
      min-inline-size:0;min-block-size:30px;border-radius:var(--agy-usage-radius-control);color:var(--agy-side-title)}
    [data-agy-usage-sidebar] :is(button,.agy-side-row):hover {background:var(--agy-side-hover)}
    [data-agy-usage-sidebar] .agy-side-row:has([aria-current]) {background:var(--agy-side-hover);color:var(--agy-usage-ink)}
    [data-agy-usage-sidebar] .agy-side-row a {min-width:0;flex:1;align-self:stretch;align-content:center;
      overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:inherit;text-decoration:none}
    [data-agy-usage-sidebar] .agy-side-row a::before {content:"";position:absolute;inset:0;border-radius:inherit}
    [data-agy-usage-sidebar] .agy-side-row a:focus-visible {outline:none}
    [data-agy-usage-sidebar] .agy-side-row a:focus-visible::before {outline:2px solid var(--agy-usage-accent);outline-offset:-2px}
    [data-agy-usage-sidebar] .agy-side-row small {white-space:nowrap;color:var(--agy-side-muted);font-size:11px}
    [data-agy-usage-sidebar] .agy-side-row [data-tone="waiting"] {padding:1px 6px;border-radius:4px;
      color:var(--agy-usage-warn);background:var(--agy-usage-warn-soft)}
    [data-agy-usage-sidebar] :is(.agy-side-running,.agy-side-background) {flex:none;color:var(--agy-side-muted);pointer-events:none}
    [data-agy-usage-sidebar] .agy-side-running {display:grid;grid-template-columns:repeat(2,4px);gap:2px;margin-inline:4px}
    [data-agy-usage-sidebar] .agy-side-background {display:flex;margin-inline:1px}
    [data-agy-usage-sidebar] .agy-side-running > i {width:4px;height:4px;border-radius:50%;background:currentColor}
    [data-agy-usage-sidebar] .agy-side-running > i:nth-child(n+2) {opacity:.48}
    @media (prefers-reduced-motion: no-preference) {
      [data-agy-usage-sidebar] .agy-side-running > i {animation:agy-side-run 1.6s ease-in-out infinite}
      [data-agy-usage-sidebar] .agy-side-running > i:nth-child(2) {animation-delay:-1.2s}
      [data-agy-usage-sidebar] .agy-side-running > i:nth-child(4) {animation-delay:-.8s}
      [data-agy-usage-sidebar] .agy-side-running > i:nth-child(3) {animation-delay:-.4s}
    }
    @keyframes agy-side-run {0%,100% {opacity:1} 55% {opacity:.32}}
    [data-agy-usage-sidebar] .agy-side-unread {width:6px;height:6px;border-radius:50%;margin-inline:6px;background:var(--agy-usage-accent);pointer-events:none}
    [data-agy-usage-sidebar] .agy-side-empty {padding:4px 8px 4px 28px;color:var(--agy-side-muted);font-size:12px}
    [data-agy-usage-sidebar] .agy-side-settings {width:min(220px,calc(100vw - 16px));padding:12px;
      border:1px solid var(--agy-usage-line);border-radius:var(--agy-usage-radius-menu);background:var(--agy-usage-panel);
      color:var(--agy-usage-ink);box-shadow:var(--agy-usage-shadow);font:12.5px/1.5 var(--agy-usage-font)}
    [data-agy-usage-sidebar] .agy-side-settings:popover-open {display:grid;gap:10px}
    @supports (position-area:block-end span-inline-start) {
      [data-agy-usage-sidebar] .agy-side-settings {inset:auto;margin:var(--agy-usage-menu-gap) 0;position-area:block-end span-inline-start;
        position-try-fallbacks:flip-block,flip-inline,flip-block flip-inline}
    }
    [data-agy-usage-sidebar] .agy-side-settings label {display:grid;gap:4px;color:var(--agy-side-muted)}
    [data-agy-usage-sidebar] .agy-side-settings select {width:100%;min-width:0;height:var(--agy-usage-control-h);padding-inline:8px;
      background:var(--agy-usage-panel);color:var(--agy-usage-ink);border:1px solid var(--agy-usage-line);
      border-radius:var(--agy-usage-radius-control);font:inherit}
    [data-agy-usage-sidebar] .agy-side-settings button {justify-self:start;min-block-size:26px;padding-inline:6px}
    [data-agy-usage-sidebar] .agy-side-pin {position:relative;opacity:0;pointer-events:none}
    [data-agy-usage-sidebar] .agy-side-row:is(:hover,:focus-within) .agy-side-pin,
    [data-agy-usage-sidebar] .agy-side-pin[aria-pressed=true] {opacity:1}
    [data-agy-usage-sidebar] .agy-side-row:is(:hover,:focus-within) .agy-side-pin,
    [data-agy-usage-sidebar] .agy-side-pin:focus-visible {pointer-events:auto}
    @media (hover:none) {[data-agy-usage-sidebar] .agy-side-pin {opacity:1;pointer-events:auto}}
    [data-agy-usage-preview] {width:292px;padding:12px}
    [data-agy-usage-preview] header {padding:0 0 8px;margin:0 0 8px;font-size:13px}
    [data-agy-usage-preview] dl {margin:0;gap:8px 12px;align-items:center}
    [data-agy-usage-preview] dd {display:flex;justify-content:flex-end;gap:8px;flex-wrap:wrap;font-weight:500}
    [data-agy-usage-preview] dd span {white-space:nowrap}
    .agy-usage-running-control {display:inline-flex;flex:none}
    .agy-usage-running-control[hidden] {display:none}
    .agy-usage-header-pill.agy-usage-running[data-active] {--agy-state-dot:var(--agy-usage-accent);font-weight:550}
    .agy-usage-header-pill.agy-usage-running[data-active][data-completed] {--agy-state-dot:var(--agy-usage-good)}
    .agy-usage-header-pill.agy-usage-running[data-attention] {--agy-state-dot:var(--agy-usage-warn)}
    .agy-usage-header-pill.agy-usage-running:is([data-active],[data-attention])::before {content:"";width:6px;height:6px;border-radius:50%;background:var(--agy-state-dot);flex:none}
    .agy-usage-header-pill:is(.agy-usage-task[data-measured],.agy-usage-running[data-active],.agy-usage-running[data-attention]) {
      border:1px solid var(--agy-usage-line);background:var(--agy-usage-panel);color:var(--agy-usage-ink)}
    .agy-usage-header-pill:is(.agy-usage-task[data-measured],.agy-usage-running[data-active],.agy-usage-running[data-attention]):hover {background:var(--agy-usage-hover)}
    [data-agy-usage-running-list] {width:min(320px,calc(100vw - 24px));padding:8px;max-height:min(420px,calc(100dvh - 24px));overflow:auto;overscroll-behavior:contain}
    [data-agy-usage-running-list] header {padding:2px 6px 8px;margin-bottom:4px}
    [data-agy-usage-running-list] section:not([hidden]) ~ section:not([hidden]) {border-block-start:1px solid var(--agy-usage-line);margin-block-start:6px;padding-block-start:6px}
    [data-agy-usage-running-list] h3 {margin:0;padding:4px 6px;color:var(--agy-usage-faint);font:inherit;font-size:11px;font-weight:600;letter-spacing:.01em}
    [data-agy-usage-running-list] ul {list-style:none;margin:0;padding:0}
    [data-agy-usage-running-list] a {display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:3px 8px;
      min-block-size:30px;padding:4px 8px;border-radius:var(--agy-usage-radius-control);text-decoration:none;color:inherit}
    [data-agy-usage-running-list] a:hover {background:var(--agy-usage-hover)}
    [data-agy-usage-running-list] a:focus-visible {outline:2px solid var(--agy-usage-accent);outline-offset:-2px}
    [data-agy-usage-running-list] a[aria-current="page"] {color:var(--agy-usage-accent);background:var(--agy-usage-accent-soft)}
    [data-agy-usage-running-list] a span:first-child {min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    [data-agy-usage-running-list] a span:nth-child(2), [data-agy-usage-running-list] p {color:var(--agy-usage-dim);font-size:11px}
    [data-agy-usage-running-list] a span:nth-child(2) {white-space:nowrap}
    [data-agy-usage-running-list] a span.agy-usage-activity-outcome {color:var(--agy-usage-warn)}
    [data-agy-usage-running-list] a .agy-activity-note {grid-column:1/-1;min-width:0;margin:0;overflow:hidden;text-overflow:ellipsis;
      white-space:nowrap;color:var(--agy-usage-dim);font-size:11px;line-height:1.4}
    [data-agy-usage-running-list] .agy-activity-step {grid-column:1/-1;min-width:0;margin:0;overflow:hidden;text-overflow:ellipsis;
      white-space:nowrap;color:var(--agy-usage-ink);font-size:11px}
    [data-agy-usage-running-list] p {margin:0;padding:5px 6px}
  `;
  // 旧版注入留下的同款基础样式一并清掉，重复注入不再累积。
  for (const stale of document.querySelectorAll("style")) {
    if (stale !== styles && stale.textContent.includes("[data-agy-usage-slot] {flex:1 1 0px")) stale.remove();
  }
  document.head.append(styles);
  const decimal = v => v == null ? "暂无数据" : value(Math.round(v * 10) / 10);
  const duration = seconds => seconds == null ? "暂无数据" : seconds < 60
    ? decimal(seconds) + " 秒" : Math.floor(seconds / 60) + " 分 " + Math.round(seconds % 60) + " 秒";

  function tokenIcon(size) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    for (const [key, value] of Object.entries({viewBox:"0 0 24 24",width:size,height:size,fill:"none",
      stroke:"currentColor","stroke-width":"1.6","stroke-linecap":"round","stroke-linejoin":"round","aria-hidden":"true"})) {
      svg.setAttribute(key, value);
    }
    const path = document.createElementNS(svg.namespaceURI, "path");
    path.setAttribute("d", "M20 5c0 2-4 3-8 3S4 7 4 5s4-3 8-3 8 1 8 3ZM4 5v14c0 2 4 3 8 3s8-1 8-3V5M4 12c0 2 4 3 8 3s8-1 8-3");
    svg.append(path);
    return svg;
  }

  function makeBar() {
    const slot = document.createElement("div");
    slot.setAttribute("data-agy-usage-slot", "");
    slot.dataset.layout = "summary";
    const modelCompare = document.createElement("button");
    modelCompare.type = "button";
    modelCompare.setAttribute("data-agy-model-compare", "");
    modelCompare.setAttribute("aria-label", "对比模型");
    modelCompare.title = "对比模型";
    modelCompare.innerHTML = '<svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 3v10M3 5h2m-2 3h2m-2 3h2m6-6h2m-2 3h2m-2 3h2"/></svg>';
    function openComparison(opener) {
      const input = slot.closest(selector);
      if (input) state.open?.(conversation(input), opener, {view:"models", model:model(input)});
    }
    modelCompare.addEventListener("click", () => openComparison(modelCompare));
    const bar = document.createElement("div");
    bar.setAttribute(attr, "");
    bar.setAttribute("role", "group");
    bar.setAttribute("aria-label", "Antigravity 会话用量");
    slot.append(bar);
    const popup = document.createElement("div");
    popup.setAttribute("data-agy-usage-popup","");
    popup.setAttribute("popover","manual");
    popup.id = "agy-usage-popup-" + crypto.randomUUID();
    document.body.append(popup);
    let active;
    let closeTimer;
    let frame = 0;
    let painted = "";
    const hide = () => {
      clearTimeout(closeTimer);
      cancelAnimationFrame(frame);
      frame = 0;
      if (popup.matches(":popover-open")) popup.hidePopover();
      releaseOverlay(slot);
      active?.setAttribute("aria-expanded","false");
      active = undefined;
      painted = "";
    };
    const pinned = () => overlay?.owner === slot && overlay.fixed;
    const closeSoon = () => {
      clearTimeout(closeTimer);
      if (!pinned()) closeTimer = setTimeout(hide,140);
    };
    const position = () => {
      if (!active) return;
      const box=active.getBoundingClientRect();
      if (!box.width || !box.height) { hide();return; }
      const bounds=popup.getBoundingClientRect();
      const left=Math.max(12,Math.min(box.left,innerWidth-bounds.width-12))+"px";
      const above=box.top-bounds.height-8;
      const top=(above>=12 ? above : Math.max(12,Math.min(innerHeight-bounds.height-12,box.bottom+8)))+"px";
      if (popup.style.left !== left) popup.style.left=left;
      if (popup.style.top !== top) popup.style.top=top;
    };
    const follow = () => {
      frame = 0;
      position();
      if (active) frame = requestAnimationFrame(follow);
    };
    function paintTokenDetail({title, tokens}) {
      const heading = document.createElement("h2");
      heading.className = "agy-token-heading";
      heading.append(tokenIcon(16), title);
      const metrics = document.createElement("dl");
      metrics.className = "agy-token-metrics";
      const figures = [["累计用量", value(tokens.total), tokens.total == null ? "" : " tok"],
        ["缓存命中率", tokens.hit == null ? "—" : decimal(tokens.hit) + "%", ""]];
      for (const [label, reading, unit] of figures) {
        const metric = document.createElement("div");
        const dt = document.createElement("dt");
        const dd = document.createElement("dd");
        dt.textContent = label;
        dd.textContent = reading;
        if (unit) {
          const suffix = document.createElement("span");
          suffix.textContent = unit;
          dd.append(suffix);
        }
        metric.append(dt, dd);
        metrics.append(metric);
      }
      const breakdown = document.createElement("figure");
      breakdown.className = "agy-token-breakdown";
      const caption = document.createElement("figcaption");
      caption.textContent = "用量构成";
      const stack = document.createElement("div");
      stack.className = "agy-token-stack";
      stack.setAttribute("aria-hidden", "true");
      const list = document.createElement("dl");
      const total = tokens.rows.reduce((sum, [, , amount]) => sum + (amount ?? 0), 0);
      for (const [series, label, amount] of tokens.rows) {
        const dt = document.createElement("dt");
        const dd = document.createElement("dd");
        dt.dataset.series = series;
        dt.textContent = label;
        dd.textContent = value(amount);
        list.append(dt, dd);
        if (amount > 0) {
          const segment = document.createElement("span");
          segment.dataset.series = series;
          segment.style.flex = String(amount / total);
          stack.append(segment);
        }
      }
      breakdown.append(caption);
      if (total > 0) breakdown.append(stack);
      breakdown.append(list);
      popup.replaceChildren(heading, metrics, breakdown);
    }
    const paint = () => {
      if (!active) return;
      const content=active.detail;
      if (!content) return;
      const reading = JSON.stringify(content);
      if (reading === painted) return;
      painted = reading;
      popup.toggleAttribute("data-agy-token-detail", Boolean(content.tokens));
      if (content.tokens) {
        paintTokenDetail(content);
        position();
        return;
      }
      const header=document.createElement("header");
      const title=document.createElement("span");title.textContent=content.title;
      const value=document.createElement("span");value.textContent=content.value;
      header.append(title,value);
      const list=document.createElement("dl");
      content.rows.forEach(([name,reading])=>{
        const dt=document.createElement("dt");dt.textContent=name;
        const dd=document.createElement("dd");dd.textContent=reading;
        list.append(dt,dd);
      });
      const expanded = popup.querySelector("details")?.open;
      popup.replaceChildren(header);
      if (content.progress != null) {
        const meter=document.createElement("progress");meter.max=100;
        meter.value=Math.max(0,Math.min(100,content.progress));
        meter.setAttribute("aria-label",content.progressLabel || "上下文已用");
        if (content.progressTone) meter.dataset.tone = content.progressTone;
        popup.append(meter);
      }
      popup.append(list);
      if (content.speeds?.length > 1) {
        const chart = document.createElement("figure");
        chart.className = "agy-usage-throughput";
        const caption = document.createElement("figcaption");
        caption.textContent = `最近 ${content.speeds.length} 次有效调用 · tok/s`;
        const bars = document.createElement("div");
        const maximum = Math.max(...content.speeds);
        bars.setAttribute("aria-label", content.speeds.join("、") + " Token 每秒");
        bars.setAttribute("role", "img");
        for (const rate of content.speeds) {
          const mark = document.createElement("i");
          mark.title = rate + " tok/s";
          mark.style.height = 100 * rate / maximum + "%";
          bars.append(mark);
        }
        chart.append(caption, bars);
        popup.append(chart);
      }
      if (content.items?.length) {
        const disclosure = document.createElement("details");
        disclosure.open = expanded ?? Boolean(content.items.some(item => item.state === "in_progress"));
        const label = document.createElement("summary");
        label.textContent = "阶段清单";
        const items = document.createElement("ol");
        for (const step of content.items) {
          const item = document.createElement("li");
          item.toggleAttribute("data-done", step.state === "done");
          item.textContent = ({done:"已完成 · ", in_progress:"进行中 · ", pending:"待开始 · "}[step.state] || "") + step.title;
          items.append(item);
        }
        disclosure.append(label, items);
        popup.append(disclosure);
      }
      if(content.note){const note=document.createElement("small");note.textContent=content.note;popup.append(note);}
      if (content.modelCompare) {
        const compare = document.createElement("button");
        compare.className = "agy-usage-popup-action";
        compare.type = "button";
        compare.textContent = "对比模型";
        compare.addEventListener("click", () => {
          const opener = active;
          hide();
          openComparison(opener);
        });
        popup.append(compare);
      }
      position();
    };
    function show(button, fixed = false) {
      if (pinned() && active !== button && !fixed) return;
      if (!claimOverlay(slot, hide, fixed)) return;
      clearTimeout(closeTimer);
      active?.setAttribute("aria-expanded","false");
      active=button;
      button.setAttribute("aria-expanded","true");
      paint();
      if (!popup.matches(":popover-open")) popup.showPopover();
      position();
      if (active && !frame) frame = requestAnimationFrame(follow);
    }
    const pills=["会话统计","Token 用量","上下文","额度","任务进度","会话用量"].map((name,index)=>{
      const button=document.createElement("button");
      button.type="button";button.className="agy-usage-pill";
      button.setAttribute("aria-label",name);
      button.setAttribute("aria-controls",popup.id);
      button.setAttribute("aria-expanded","false");
      const icon=document.createElement("span");
      icon.className="agy-usage-icon";
      if(index===2 || index===4) icon.classList.add("agy-usage-ring");
      icon.setAttribute("aria-hidden","true");
      style(icon,{fontSize:"13px",lineHeight:"14px"});
      if (index === 1) icon.append(tokenIcon(13));
      if (index === 0) {
        const svg=document.createElementNS("http://www.w3.org/2000/svg","svg");
        for (const [key,value] of Object.entries({viewBox:"0 0 24 24",width:"13",height:"13",
          fill:"none",stroke:"currentColor","stroke-width":"1.6","stroke-linecap":"round","stroke-linejoin":"round"})) svg.setAttribute(key,value);
        const path=document.createElementNS(svg.namespaceURI,"path");
        path.setAttribute("d","M4 17a9 9 0 1 1 16 0M12 13l4-5M12 17h.01");
        svg.append(path);icon.append(svg);
      }
      const text=document.createElement("span");
      const reading = new Text("—");
      text.append(reading);
      const expanded = index < 3 ? document.createElement("span") : null;
      const steps = index === 0 ? document.createElement("span") : null;
      if(index===5) {
        button.classList.add("agy-usage-summary");
        const summaryIcon=document.createElement("span");
        summaryIcon.className="agy-usage-launcher-icon";
        summaryIcon.setAttribute("aria-hidden","true");
        summaryIcon.append(...Array.from({length:3}, () => document.createElement("i")));
        button.append(summaryIcon);
      } else if(index===3 || index===4) {
        button.className="agy-usage-header-pill";
        if (index===4) {button.classList.add("agy-usage-task");button.append(icon);}
        button.append(text);
      }
      else {
        text.className = "agy-usage-reading";
        text.setAttribute("aria-hidden", "true");
        button.dataset.reading = ["rounds", "cache", "context"][index];
        button.append(icon,text);
        for (const suffix of [expanded, steps]) {
          if (!suffix) continue;
          suffix.hidden = true;
          text.append(suffix);
        }
      }
      button.addEventListener("pointerenter",()=>show(button));
      button.addEventListener("pointerleave",()=>{if(active===button)closeSoon();});
      button.addEventListener("focus",()=>show(button));
      button.addEventListener("blur",()=>{if(active===button)closeSoon();});
      button.addEventListener("click",event=>{
        event.stopPropagation();
        if (index === 4 && state.openTaskOverview?.(input)) {hide(); return;}
        if(pinned()&&active===button) hide();
        else show(button,true);
      });
      if(index<3 || index===5) bar.append(button);
      return {button,text:reading,expanded,steps,icon,name};
    });
    const ring=pills[2].icon;
    popup.addEventListener("pointerenter",()=>clearTimeout(closeTimer));
    popup.addEventListener("pointerleave",closeSoon);
    const escape=e=>{if(e.key==="Escape"&&active){hide();e.stopPropagation();}};
    const outside=e=>{if(!bar.contains(e.target)&&!popup.contains(e.target)&&!pills.some(p=>p.button.contains(e.target)))hide();};
    document.addEventListener("pointerdown",outside,true);
    document.addEventListener("keydown",escape,true);
    let measuredFooter;
    let measuredActions;
    let measuredControls;
    let layoutKey;
    let titledModel;
    let addedTitle;
    const readings = [pills[1], pills[2], pills[0]].map(pill => pill.button);
    const fullReadings = [pills[0], pills[1], pills[2]].map(({button, expanded}) => ({button, label:expanded}));
    fullReadings.push({button:pills[0].button, label:pills[0].steps});
    const overview = pills[5].button;
    bar.prepend(...readings);
    function clearModelTitle() {
      if (titledModel?.getAttribute("title") === addedTitle) titledModel?.removeAttribute("title");
      titledModel = addedTitle = undefined;
    }
    function layout() {
      bar.toggleAttribute("data-icons", state.display.icons);
      const footer = slot.parentElement;
      const trigger = footer?.querySelector('[data-testid="model-selector-trigger"]');
      if (!footer?.classList.contains("agy-composer-footer") || !trigger || !footer.clientWidth) {
        clearModelTitle();
        return;
      }
      const controls = footer.firstElementChild;
      const parts = modelParts(trigger).filter(part => part.getClientRects().length);
      const actions = slot.nextElementSibling;
      if (!parts.length || !actions) return;
      if (measuredFooter !== footer || measuredActions !== actions || measuredControls !== controls) {
        observer.disconnect();
        observer.observe(footer);
        observer.observe(actions);
        // 模型名变长会挤窄用量列，但 footer 宽度不变 —— 必须也盯住 slot 自己。
        observer.observe(slot);
        modelObserver.disconnect();
        modelObserver.observe(controls, {subtree:true,childList:true,characterData:true,attributes:true,
          attributeFilter:["class","style","hidden","aria-hidden","data-icon","data-context-window"]});
        measuredFooter = footer;
        measuredActions = actions;
        measuredControls = controls;
        layoutKey = undefined;
      }
      const leadingWidth = [...controls.children]
        .filter(control => !control.contains(trigger)).reduce((width, control) => width + control.offsetWidth, 0);
      const side = slot.hasAttribute("data-side-question");
      const next = JSON.stringify([state.display.icons, side, footer.clientWidth, slot.clientWidth, bar.clientWidth,
        actions.offsetWidth, leadingWidth, ...parts.map(part => part.textContent),
        ...readings.map(button => button.textContent)]);
      if (next === layoutKey) return;
      layoutKey = next;
      clearModelTitle();
      slot.dataset.layout = "full";
      const available = bar.getBoundingClientRect().width - 1;
      const minGap = parseFloat(getComputedStyle(bar).getPropertyValue("--agy-reading-gap")) || 0;
      overview.hidden = false;
      const overviewWidth = overview.getBoundingClientRect().width;
      const modelFits = parts.every(part => part.clientWidth > 0 && part.scrollWidth <= part.clientWidth + 1);
      for (const {label} of fullReadings) label.hidden = true;
      const sizes = readings.map(button => {
        button.hidden = false;
        return button.getBoundingClientRect().width;
      });
      const needsOverview = size => side || size < readings.length;
      const required = size => {
        const summary = needsOverview(size);
        return sizes.slice(0, size).reduce((sum, width) => sum + width, 0)
          + (summary ? overviewWidth : 0) + (size + Number(summary) + 1) * minGap;
      };
      const count = (modelFits && [3, 2, 1].find(size => required(size) <= available)) || 0;
      readings.forEach((button, index) => { button.hidden = index >= count; });
      overview.hidden = !needsOverview(count);
      if (count === readings.length && !state.display.icons) {
        let spare = available - required(count);
        for (const {button, label} of fullReadings) {
          if (!label.textContent) continue;
          const base = button.getBoundingClientRect().width;
          label.hidden = false;
          const cost = button.getBoundingClientRect().width - base;
          if (cost <= spare) spare -= cost;
          else label.hidden = true;
        }
      }
      if (!count && (!modelFits || available < overviewWidth + 2 * minGap)) {
        slot.dataset.layout = "summary";
        const clipped = parts.find(part => part.scrollWidth > part.clientWidth + 1);
        if (clipped && !clipped.hasAttribute("title")) {
          titledModel = clipped;
          addedTitle = parts.map(part => part.textContent.trim()).join(" ");
          clipped.setAttribute("title", addedTitle);
        }
        return;
      }
      slot.dataset.layout = count === readings.length ? "full" : "partial";
    }
    const observer = new ResizeObserver(layout);
    const modelObserver = new MutationObserver(() => { layoutKey = undefined; layout(); });
    document.fonts?.ready.then(() => { layoutKey = undefined; if (slot.isConnected) layout(); });
    slot.usage={pills,ring,paint,layout,modelCompare,destroy(){observer.disconnect();modelObserver.disconnect();clearModelTitle();hide();popup.remove();modelCompare.remove();pills.slice(3,5).forEach(pill=>pill.button.remove());
      document.removeEventListener("pointerdown",outside,true);document.removeEventListener("keydown",escape,true);}};
    return slot;
  }

  function conversationFor(toolbar) {
    const bounds = toolbar.getBoundingClientRect();
    for (let node = toolbar.parentElement; node; node = node.parentElement) {
      const pane = [...node.querySelectorAll('[data-testid="conversation-view"][data-cascade-id]')].find(view => {
        const box = view.getBoundingClientRect();
        const anchor=bounds.left+Math.min(bounds.width/2,16);
        return box.height && anchor > box.left && anchor <= box.right + 2
          && box.top >= bounds.bottom && box.top - bounds.bottom <= 20;
      });
      if (pane) return pane.dataset.cascadeId;
    }
    return "";
  }

  function positionBelow(anchor, popup) {
    const bounds = anchor.getBoundingClientRect();
    popup.style.left = Math.max(12, Math.min(bounds.right - popup.offsetWidth, innerWidth - popup.offsetWidth - 12)) + "px";
    popup.style.top = Math.max(10, Math.min(bounds.bottom + 8, innerHeight - popup.offsetHeight - 12)) + "px";
  }

  function makeActivityList() {
    const control = document.createElement("span");
    control.className = "agy-usage-running-control";
    control.hidden = true;
    const trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "agy-usage-header-pill agy-usage-running";
    const popup = document.createElement("nav");
    popup.id = "agy-usage-running-" + crypto.randomUUID();
    popup.setAttribute("data-agy-usage-popup", "");
    popup.setAttribute("data-agy-usage-running-list", "");
    popup.setAttribute("popover", "manual");
    trigger.setAttribute("aria-controls", popup.id);
    trigger.setAttribute("aria-expanded", "false");
    const title = document.createElement("header");
    title.id = popup.id + "-title";
    title.textContent = "会话状态";
    popup.setAttribute("aria-labelledby", title.id);
    const groups = Object.fromEntries(["pending", "running", "completed"].map(key => {
      const section = document.createElement("section");
      const heading = document.createElement("h3");
      const list = document.createElement("ul");
      section.append(heading, list);
      return [key, {section, heading, list}];
    }));
    const labels = {
      reply: "待回复", approval: "待批准", review: "待审阅", confirmation: "待确认",
      running: "运行中", busy: "忙碌", background: "后台任务", canceling: "取消中",
      success: "已完成", error: "运行异常", canceled: "已取消", interrupted: "已中断", limit: "达到限制"
    };
    const empty = document.createElement("p");
    empty.textContent = "暂无会话动态";
    popup.append(title, ...Object.values(groups).map(group => group.section), empty);
    control.append(trigger, popup);
    const events = new AbortController();
    const listen = {signal: events.signal};
    let timer;
    let previous = "";
    const opened = () => popup.matches(":popover-open");
    const pinned = () => overlay?.owner === trigger && overlay.fixed;

    function close() {
      clearTimeout(timer);
      if (opened()) popup.hidePopover();
      trigger.setAttribute("aria-expanded", "false");
      releaseOverlay(trigger);
    }
    function open(fixed = false) {
      clearTimeout(timer);
      if (!control.isConnected || control.hidden || !claimOverlay(trigger, close, fixed)) return;
      if (!opened()) popup.showPopover();
      trigger.setAttribute("aria-expanded", "true");
      positionBelow(trigger, popup);
    }
    function closeSoon() {
      clearTimeout(timer);
      timer = setTimeout(() => {
        if (!control.matches(":hover, :focus-within")) close();
      }, 230);
    }
    trigger.addEventListener("pointerenter", event => {
      if (event.pointerType === "touch") return;
      clearTimeout(timer);
      if (!opened()) timer = setTimeout(open, 180);
    });
    trigger.addEventListener("focus", () => {
      if (!opened() && trigger.matches(":focus-visible")) open();
    });
    trigger.addEventListener("click", () => { if (pinned()) close(); else open(true); });
    control.addEventListener("pointerleave", closeSoon);
    popup.addEventListener("pointerenter", () => clearTimeout(timer));
    control.addEventListener("focusout", closeSoon);
    document.addEventListener("pointerdown", event => {
      if (!control.contains(event.target)) close();
    }, {...listen, capture: true});
    document.addEventListener("keydown", event => {
      if (event.key !== "Escape" || !opened()) return;
      if (popup.contains(document.activeElement)) trigger.focus();
      close();
      event.preventDefault();
      event.stopPropagation();
    }, {...listen, capture: true});
    window.addEventListener("resize", () => { if (opened()) positionBelow(trigger, popup); }, listen);
    popup.addEventListener("click", event => {
      const link = event.target.closest("a[data-conversation]");
      if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
      const native = document.querySelector('[data-testid="conversation-row-sidebar"] a[href="' + link.getAttribute("href") + '"]');
      const router = window.__TSR_ROUTER__;
      close();
      if (native) {
        event.preventDefault();
        native.click();
      } else if (typeof router?.navigate === "function" && router.routesByPath?.["/c/$cascadeId"]) {
        event.preventDefault();
        router.navigate({to:"/c/$cascadeId",params:{cascadeId:link.dataset.conversation}});
      }
    });

    control.update = (activity, current) => {
      control.hidden = !activity;
      if (control.hidden) {
        close();
        return;
      }
      const {pending = [], running, completed} = activity;
      const now = Date.now() / 1000;
      const key = JSON.stringify([pending, running, completed, current, (pending.length || running.length) && Math.floor(now / 30)]);
      if (key === previous) return;
      previous = key;
      const pendingStates = Object.groupBy(pending, item => item.state);
      const stateNames = Object.keys(pendingStates);
      const pendingLabel = stateNames.length === 1 ? labels[stateNames[0]] : "待处理";
      const runningLabel = running.length && running.every(item => item.state === running[0].state)
        ? labels[running[0].state] || "运行中" : "运行中";
      const hasActive = pending.length || running.length;
      const hasIssues = completed.some(item => item.outcome !== "success");
      const counts = [pending.length && `${pendingLabel} ${value(pending.length)}`,
        running.length && `${runningLabel} ${value(running.length)}`].filter(Boolean);
      const unread = completed.length && `${hasIssues ? "待查看" : "已完成"} ${value(completed.length)}`;
      trigger.textContent = counts.join(" · ") || unread || "会话状态";
      trigger.setAttribute("aria-description", [...counts, unread].filter(Boolean).join("，") || empty.textContent);
      trigger.toggleAttribute("data-active", Boolean(hasActive || completed.length));
      trigger.toggleAttribute("data-completed", !hasActive && !hasIssues);
      trigger.toggleAttribute("data-attention", Boolean(pending.length || !hasActive && hasIssues));
      empty.hidden = Boolean(hasActive || completed.length);
      const focusedId = popup.contains(document.activeElement) && document.activeElement.dataset.conversation;
      let focusedLink;
      for (const [name, label, items] of [["pending", "待处理", pending],
        ["running", "执行中", running], ["completed", "已结束 · 未查看", completed]]) {
        const {section, heading, list} = groups[name];
        section.hidden = !items.length;
        heading.textContent = label + " " + value(items.length);
        list.replaceChildren(...items.map(({id, title, state, outcome, subagent, started, lastActivity, step,
          toolRunning, toolStarted, activeChildren, activityRecorded}) => {
          const row = document.createElement("li");
          const link = document.createElement("a");
          link.href = "/c/" + id;
          link.dataset.conversation = id;
          if (id === current) link.setAttribute("aria-current", "page");
          const name = document.createElement("span");
          name.textContent = title;
          name.title = title;
          link.append(name);
          const idle = lastActivity ? Math.max(0, now - lastActivity) : null;
          const quiet = Boolean(activityRecorded && state === "running" && !toolRunning && !activeChildren && idle >= 600);
          const long = Boolean(toolRunning && toolStarted && now - toolStarted >= 300);
          const statusLabel = quiet ? "可能停滞" : long ? "长时间运行" : labels[state || outcome];
          if (statusLabel) {
            const status = document.createElement("span");
            status.textContent = (subagent ? "子任务 · " : "") + statusLabel;
            if (quiet || ["reply", "approval", "review", "confirmation"].includes(state)
                || outcome && outcome !== "success") status.className = "agy-usage-activity-outcome";
            link.append(status);
          }
          if (!outcome) {
            const elapsed = seconds => seconds < 60 ? "不到 1 分钟" : seconds < 3600
              ? value(Math.floor(seconds / 60), " 分钟") : duration(seconds);
            if (step) {
              const current = document.createElement("small");
              current.className = "agy-activity-step";
              current.textContent = current.title = (toolRunning ? "当前 " : "最近 ") + step;
              link.append(current);
            }
            const details = [activeChildren ? value(activeChildren, " 个子任务运行") : "",
              started ? "本轮 " + elapsed(Math.max(0, now - started)) : "",
              idle != null ? idle < 60 ? "刚有活动" : elapsed(idle) + "前有活动" : ""].filter(Boolean);
            if (details.length) {
              const note = document.createElement("small");
              note.className = "agy-activity-note";
              note.textContent = note.title = details.join(" · ");
              link.append(note);
            }
          }
          if (id === focusedId) focusedLink = link;
          row.append(link);
          return row;
        }));
      }
      if (focusedId && opened()) (focusedLink || trigger).focus({preventScroll: true});
      if (opened()) positionBelow(trigger, popup);
    };
    control.destroy = () => { close(); events.abort(); control.remove(); };
    return control;
  }

  function makeLauncher(toolbar) {
    const history = document.createElement("button");
    history.type = "button";
    history.setAttribute(launcherAttr, "");
    history.setAttribute("aria-haspopup", "dialog");
    const icon = document.createElement("span");
    icon.className = "agy-usage-launcher-icon";
    icon.setAttribute("aria-hidden", "true");
    icon.append(...Array.from({length:3}, () => document.createElement("i")));
    history.append(icon, document.createTextNode("用量看板"));
    const preview = document.createElement("div");
    preview.id = "agy-usage-preview-" + crypto.randomUUID();
    preview.setAttribute("data-agy-usage-popup", "");
    preview.setAttribute("data-agy-usage-preview", "");
    preview.setAttribute("popover", "manual");
    preview.setAttribute("role", "tooltip");
    document.body.append(preview);
    history.setAttribute("aria-describedby", preview.id);
    const header = document.createElement("header");
    header.textContent = "API 参考费用";
    const details = document.createElement("dl");
    const readings = ["当前会话", "近 7 天合计"].map(label => {
      const term = document.createElement("dt");
      term.textContent = label;
      const detail = document.createElement("dd");
      const usd = document.createElement("span");
      const cny = document.createElement("span");
      detail.append(usd, cny);
      details.append(term, detail);
      return {usd, cny};
    });
    preview.append(header, details);
    let timer;
    const opened = () => preview.matches(":popover-open");
    function close() {
      clearTimeout(timer);
      if (opened()) preview.hidePopover();
      releaseOverlay(history);
    }
    function position() {
      positionBelow(history, preview);
    }
    function schedule() {
      clearTimeout(timer);
      if (opened() || overlay?.fixed || state.dismiss) return;
      timer = setTimeout(() => {
        if (!history.isConnected || !claimOverlay(history, close)) return;
        preview.showPopover();
        position();
      }, 180);
    }
    function closeSoon() {
      clearTimeout(timer);
      timer = setTimeout(close, 140);
    }
    history.addEventListener("pointerenter", schedule);
    history.addEventListener("pointerleave", closeSoon);
    history.addEventListener("focus", () => { if (history.matches(":focus-visible")) schedule(); });
    history.addEventListener("blur", closeSoon);
    preview.addEventListener("pointerenter", () => clearTimeout(timer));
    preview.addEventListener("pointerleave", closeSoon);
    function escape(event) {
      if (event.key === "Escape" && opened()) {
        close();
        event.preventDefault();
        event.stopPropagation();
      }
    }
    function dismissOutside(event) {
      if (!history.contains(event.target) && !preview.contains(event.target)) close();
    }
    document.addEventListener("keydown", escape, true);
    document.addEventListener("pointerdown", dismissOutside, true);
    history.addEventListener("click", event => {
      event.stopPropagation();
      close();
      state.open(conversationFor(toolbar), history);
    });
    history.updatePreview = (session, week, rate) => {
      [session, week].forEach((amount, index) => {
        const {usd, cny} = readings[index];
        const dollar = amount == null ? "US$ —" : "US$" + money.format(amount);
        const yuan = amount == null || rate == null ? "¥ —" : "¥" + money.format(amount * rate);
        if (usd.textContent !== dollar) usd.textContent = dollar;
        if (cny.textContent !== yuan) cny.textContent = yuan;
      });
      if (opened()) position();
    };
    history.destroy = () => {
      close();
      preview.remove();
      history.activityList?.destroy();
      (history.headerPills || []).forEach(button => {
        if (button.parentElement === history.parentElement) button.remove();
      });
      history.remove();
      document.removeEventListener("keydown", escape, true);
      document.removeEventListener("pointerdown", dismissOutside, true);
    };
    return history;
  }

  function placeLaunchers() {
    for (const [toolbar, button] of launchers) {
      if (toolbar.isConnected) continue;
      button.destroy();
      launchers.delete(toolbar);
    }
    for (const toolbar of document.querySelectorAll('[data-testid="pane-titlebar-toolbar"]')) {
      const more = toolbar.querySelector('[data-testid="titlebar-more-actions"]');
      const anchor = more?.parentElement || toolbar.firstElementChild || toolbar;
      let button = launchers.get(toolbar);
      if (!button) {
        button = makeLauncher(toolbar);
        button.activityList = makeActivityList();
        launchers.set(toolbar, button);
      }
      if (button.parentElement !== anchor) anchor.insertBefore(button, more || anchor.firstChild);
    }
  }

  function unreadCompletions(completed) {
    const currentRevisions = new Map(completed.map(({id, revision}) => [id, revision]));
    let changed = false;
    const remember = (id, revision) => {
      if (viewedCompletions.get(id) === revision) return;
      viewedCompletions.delete(id);
      viewedCompletions.set(id, revision);
      changed = true;
    };
    for (const {id, revision, finishedAt, inferred} of completed) {
      if (inferred && finishedAt <= completionBaseline) remember(id, revision);
    }
    // The host also treats a conversation as viewed while its window has focus.
    if (completed.length && document.visibilityState === "visible" && document.hasFocus()) {
      for (const view of document.querySelectorAll('[data-testid="conversation-view"][data-cascade-id]')) {
        const id = view.dataset.cascadeId;
        if (currentRevisions.has(id) && view.getClientRects().length && getComputedStyle(view).visibility === "visible") {
          remember(id, currentRevisions.get(id));
        }
      }
    }
    if (changed) {
      while (viewedCompletions.size > 512) viewedCompletions.delete(viewedCompletions.keys().next().value);
      saveCompletionReceipts();
    }
    return completed.filter(({id, revision, finishedAt, inferred}) =>
      viewedCompletions.get(id) !== revision && (!inferred || finishedAt > completionBaseline));
  }

  function updateHeader(sessions, preview, activity) {
    const readingActivity = activity && {...activity, completed: unreadCompletions(activity.completed)};
    unreadCount = readingActivity?.completed.length || 0;
    paintUnreadTitle();
    const usedInputs = new Set();
    for (const [toolbar, launcher] of launchers) {
      const id=conversationFor(toolbar);
      const reading = sessions.find(session => session.id === id);
      launcher.updatePreview(reading?.usage?.reference_usd, preview.week_usd, preview.rate?.rate);
      const entry=[...bars.entries()].find(([input])=>conversation(input)===id && !usedInputs.has(input));
      if (entry) usedInputs.add(entry[0]);
      const buttons = entry?.[1].usage.pills.slice(3, 5).map(pill => pill.button).filter(button => !button.hidden) || [];
      for (const previous of launcher.headerPills || []) {
        if (!buttons.includes(previous) && previous.parentElement === launcher.parentElement) previous.remove();
      }
      launcher.headerPills = buttons;
      if (buttons.some((button, index) => button.nextElementSibling !== (buttons[index + 1] || launcher))) {
        launcher.before(...buttons);
      }
      const first = buttons[0] || launcher;
      if (launcher.activityList.nextElementSibling !== first) first.before(launcher.activityList);
      launcher.activityList.update(readingActivity, id);
    }
  }

  function placeBar(input, slot) {
    const trigger = modelTrigger(input);
    const footer = trigger?.closest(".agy-composer-footer");
    if (!footer || !input.contains(footer)) {
      slot.usage.modelCompare.remove();
      slot.remove();
      return;
    }
    const groups = [...footer.children].filter(element => element !== slot);
    if (groups.length === 2 && groups[0].contains(trigger)) {
      const controls = groups[0];
      const side = inSideQuestion(input);
      slot.toggleAttribute("data-side-question", side);
      if (side) slot.usage.modelCompare.remove();
      else if (slot.usage.modelCompare.parentElement !== controls) controls.append(slot.usage.modelCompare);
      if (slot.parentElement !== footer || slot.nextElementSibling !== groups[1]) groups[1].before(slot);
    } else {
      slot.usage.modelCompare.remove();
      slot.remove();
    }
  }

  state.probe = () => {
    const visibleInputs = inputs();
    const nativeSidebar = document.querySelector('[data-testid="conversation-list-sidebar"]');
    return {
      currentSession: document.visibilityState === "visible" && document.hasFocus() ? currentConversation() : null,
      inputs: visibleInputs.map(input => ({
        id: conversation(input), model: model(input), windowMode: modelTrigger(input)?.dataset.contextWindow || "",
        visibleSteps: [...(input.closest('[data-testid="conversation-view"]') ||
          input.closest('[data-testid="overview-panel-host"], [data-side-panel-body]'))
          ?.querySelectorAll("[data-step-list] > [data-step-index]") || []].map(step => Number(step.dataset.stepIndex))
      })),
      mounted: visibleInputs.every(input => bars.get(input)?.isConnected) && (!nativeSidebar || Boolean(sidebarPanel?.isConnected)),
      needDashboard: Boolean(state.needDashboard),
      request: state.request,
      displayChange: displayChanges,
      fileAction: state.fileAction || null
    };
  };

  let dashboardTheme = "";
  let dashboardAssets = null;
  let pendingDashboardOpen = null;
  let pendingDashboardTimer;
  function clearPendingDashboard() {
    clearTimeout(pendingDashboardTimer);
    pendingDashboardTimer = undefined;
    pendingDashboardOpen = null;
    state.needDashboard = false;
  }

  state.installDashboard = ({ html, css }) => {
    dashboardAssets = { html, css };
    state.needDashboard = false;
    clearTimeout(pendingDashboardTimer);
    pendingDashboardTimer = undefined;
    const queued = pendingDashboardOpen;
    pendingDashboardOpen = null;
    if (queued && state.open && state.createDashboard) {
      state.open(queued.id, queued.opener, queued.destination);
    }
  };

  state.install = ({ html, css, theme }) => {
    if (state.open) return;
    dashboardTheme = theme || "";
    if (dashboardTheme) styles.prepend(document.createTextNode(dashboardTheme));
    if (html != null && css != null) dashboardAssets = { html, css };
    state.open = (id, opener, destination) => {
      if (state.dismiss) return;
      overlay?.close();
      if (!dashboardAssets || typeof state.createDashboard !== "function") {
        pendingDashboardOpen = { id, opener, destination };
        state.needDashboard = true;
        clearTimeout(pendingDashboardTimer);
        pendingDashboardTimer = setTimeout(() => {
          if (!state.needDashboard) return;
          clearPendingDashboard();
          projectNotice("看板资源加载超时，请重试");
        }, 6000);
        return;
      }
      const { html, css } = dashboardAssets;
      const theme = dashboardTheme;
      let serial = 0;
      const epoch = crypto.randomUUID();
      let pending;
      let timeout;
      const dialog = document.createElement("dialog");
      dialog.setAttribute("data-agy-usage-dashboard", "");
      dialog.setAttribute("aria-label", "Antigravity 用量看板");
      dialog.setAttribute("closedby", "any");
      style(dialog, {
        width: "min(1160px, calc(100vw - 40px))", maxWidth: "none",
        maxHeight: "min(86vh, 900px)", padding: "0", overflow: "auto", margin: "auto",
        position: "fixed", inset: "0", zIndex: "1001",
        border: "1px solid var(--agy-usage-line)", borderRadius: "var(--agy-usage-radius-card)",
        background: "var(--agy-usage-bg)", color: "var(--agy-usage-ink)",
        boxShadow: "var(--agy-usage-modal-shadow)", overscrollBehavior: "contain"
      });
      const host = document.createElement("div");
      const root = host.attachShadow({mode: "open"});
      const sheet = new CSSStyleSheet();
      sheet.replaceSync(theme + "\n" + css);
      root.adoptedStyleSheets = [sheet];
      root.innerHTML = html;
      root.querySelector("#close-dashboard").hidden = false;
      root.querySelector("#close-dashboard").addEventListener("click", () => dialog.close());
      let pickerHadFocus = false;
      dialog.addEventListener("keydown", event => {
        if (event.key !== "Escape") return;
        pickerHadFocus = Boolean(root.querySelector("select:open"));
        if (pickerHadFocus) setTimeout(() => { pickerHadFocus = false; }, 0);
        const popover = root.querySelector(":popover-open");
        if (!popover || pickerHadFocus) return;
        event.preventDefault();
        popover.hidePopover();
        root.querySelector(`[popovertarget="${CSS.escape(popover.id)}"]`)?.focus();
      }, true);
      dialog.addEventListener("cancel", event => {
        if (pickerHadFocus) event.preventDefault();
      });
      dialog.addEventListener("pointerdown", () => { pickerHadFocus = false; }, true);
      dialog.append(host);
      if (!("closedBy" in dialog)) {
        dialog.addEventListener("click", event => {
          if (event.target !== dialog) return;
          const {left, right, top, bottom} = dialog.getBoundingClientRect();
          if (event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom) dialog.close();
        });
      }
      document.body.append(dialog);
      let view = null;
      const mount = () => {
        view = state.createDashboard(root, (filters, showCached, force) => {
          const cacheKey = JSON.stringify(filters);
          const cached = dashboardCache.get(cacheKey);
          const age = cached && Date.parse(cached.report.valid_until) > Date.now()
            ? performance.now() - cached.time : Infinity;
          if (!force && age < 5000 && !cached.report.fx.pending) return Promise.resolve(cached.report);
          if (age < 300000) showCached?.(cached.report);
          return new Promise((resolve, reject) => {
            pending = { resolve, reject, cacheKey };
            state.request = { epoch, id: ++serial, filters, force };
            timeout = setTimeout(() => {
              pending = undefined;
              state.request = null;
              reject(new Error("本机用量服务未响应，请刷新重试"));
            }, 25000);
          });
        }, id, destination);
      };
      state.finish = data => {
        if (!pending || data.epoch !== epoch || data.id !== serial) return;
        const current = pending;
        pending = undefined;
        clearTimeout(timeout);
        state.request = null;
        if (data.error) current.reject(new Error(data.error));
        else {
          dashboardCache.set(current.cacheKey,{time:performance.now(),report:data.report});
          if(dashboardCache.size>20) dashboardCache.delete(dashboardCache.keys().next().value);
          current.resolve(data.report);
        }
      };
      state.dismiss = () => dialog.close();
      dialog.addEventListener("close", () => {
        view?.dispose();
        clearTimeout(timeout);
        state.request = null;
        state.finish = null;
        state.dismiss = null;
        pending?.reject(new Error("已关闭"));
        dialog.remove();
        if (opener?.isConnected) opener.focus();
      }, {once: true});
      mount();
      dialog.showModal();
    };
  };

  let sidebarData;
  let sidebarActivity;
  let sidebarPanel;
  let sidebarList;
  let sidebarProject = sessionStorage.getItem("agy-usage-sidebar-project") || "";
  let sidebarKey = "";
  let renderedSidebarData;
  function updateSidebar(activity, incoming) {
    sidebarActivity = activity;
    if (incoming !== undefined) sidebarData = incoming;
    const data = sidebarData;
    const list = document.querySelector('[data-testid="conversation-list-sidebar"]');
    const navigation = list?.closest('[role="navigation"], nav');
    if (!navigation || !data || !activity) {
      sidebarPanel?.remove();
      return;
    }
    const make = (tag, text, className) => {
      const node = document.createElement(tag);
      if (text) node.textContent = text;
      if (className) node.className = className;
      return node;
    };
    function action(text, handler, className) {
      const button = make("button", text, className);
      button.type = "button";
      if (handler) button.addEventListener("click", handler);
      return button;
    }
    async function save(kind, key, fields) {
      const outcome = await state.sendLocalAction?.("sidebar-settings", {kind, key, ...fields});
      if (!sidebarPanel?.isConnected) return;
      const message = sidebarPanel.querySelector(".agy-side-message");
      message.hidden = Boolean(outcome?.settings);
      message.textContent = outcome?.settings ? "" : (outcome?.error || "本地设置暂不可用");
      if (outcome?.settings) {
        sidebarData = {...sidebarData, settings:outcome.settings};
        updateSidebar(sidebarActivity);
      }
    }
    if (!sidebarPanel?.isConnected || sidebarList !== list || !navigation.contains(sidebarPanel)) {
      sidebarPanel?.remove();
      sidebarList = list;
      sidebarPanel = make("div");
      sidebarPanel.setAttribute("data-agy-usage-sidebar", "");
      for (const [kind, label] of [["activity", "进行中"], ["pinned", "已置顶"], ["recent", "最近会话"]]) {
        const section = make("section");
        section.dataset.group = kind;
        const heading = make("div", "", "agy-side-heading");
        const body = make("div", "", "agy-side-body");
        body.id = "agy-usage-sidebar-" + kind;
        const toggle = action("", () => {
          show(body.hidden);
          if (kind === "recent" && sidebarProject) save("project-view", sidebarProject, {view:{expanded:!body.hidden}});
          else sessionStorage.setItem(body.id, String(!body.hidden));
        }, "agy-side-toggle");
        function show(expanded) {
          body.hidden = !expanded;
          toggle.setAttribute("aria-expanded", String(expanded));
        }
        toggle.setAttribute("aria-controls", body.id);
        toggle.append(make("span", label), make("span", "", "agy-side-count"));
        const saved = sessionStorage.getItem(body.id);
        show(saved === null ? kind !== "recent" : saved === "true");
        heading.append(toggle);
        if (kind === "recent") {
          const filter = action("⋯", null, "agy-side-options");
          filter.title = "最近会话选项";
          filter.setAttribute("aria-label", filter.title);
          const controls = make("div", "", "agy-side-settings");
          controls.id = "agy-usage-recent-settings";
          controls.setAttribute("popover", "auto");
          filter.setAttribute("popovertarget", controls.id);
          const projectLabel = make("label", "项目");
          const picker = make("select", "", "agy-side-project");
          picker.addEventListener("change", () => {
            sidebarProject = picker.value;
            sessionStorage.setItem("agy-usage-sidebar-project", sidebarProject);
            if (!sidebarProject) sessionStorage.setItem(body.id, "true");
            updateSidebar(sidebarActivity);
          });
          projectLabel.append(picker);
          const limitLabel = make("label", "显示条数");
          const limit = make("select", "", "agy-side-limit");
          limit.append(...[3,6,12,0].map(n => new Option(n ? n + " 条" : "全部", String(n))));
          limit.addEventListener("change", () => {
            if (sidebarProject) save("project-view", sidebarProject, {view:{limit:Number(limit.value), expanded:true}});
            else {
              show(true);
              sessionStorage.setItem(body.id, "true");
              save("limit", Number(limit.value));
            }
          });
          limitLabel.append(limit);
          const pinProject = action("置顶项目", () => save("projects", sidebarProject), "agy-side-project-pin");
          const openLast = action("打开上次会话", () => {
            controls.hidePopover();
            const cid = sidebarData?.settings.projectViews?.[sidebarProject]?.lastSession;
            if (cid) state.openUsageConversation?.(cid);
          }, "agy-side-open-last");
          const search = action("搜索历史会话…", () => {
            controls.hidePopover();
            state.openTaskSearch?.(filter);
          });
          controls.append(projectLabel, limitLabel, openLast, pinProject, search);
          heading.append(filter, controls);
        }
        section.append(heading, body);
        sidebarPanel.append(section);
      }
      const message = make("p", "", "agy-side-empty agy-side-message");
      message.setAttribute("role", "status");
      message.hidden = true;
      sidebarPanel.append(message);
      // Keep the host's inner project virtualizer untouched. Its outer scroller can hold both sections.
      const scroll = list.parentElement?.closest('[class~="overflow-y-auto"]');
      const parent = scroll && navigation.contains(scroll) ? scroll : navigation;
      sidebarPanel.toggleAttribute("data-in-scroll", parent !== navigation);
      let anchor = list;
      while (anchor.parentElement !== parent) anchor = anchor.parentElement;
      anchor.before(sidebarPanel);
      sidebarKey = "";
    }
    const unread = unreadCompletions(activity.completed);
    const dynamic = [...(activity.pending || []), ...activity.running, ...unread];
    if (sidebarProject && !Object.hasOwn(data.projects, sidebarProject)) sidebarProject = "";
    const currentSession = currentConversation();
    const key = JSON.stringify([dynamic.map(({id, title, state, outcome}) => [id, title, state, outcome]),
      sidebarProject, currentSession]);
    if (key === sidebarKey && data === renderedSidebarData) return;
    sidebarKey = key;
    renderedSidebarData = data;
    const {settings, projects, sessions} = data;
    const projectView = settings.projectViews?.[sidebarProject] || {};
    const projectPins = new Set(projectView.pins);
    const limit = projectView.limit ?? settings.limit;
    const byId = new Map(sessions.map(item => [item.id, item]));
    const statusById = new Map(dynamic.map(item => [item.id, item.state || item.outcome]));
    const labels = {reply:"待回复", approval:"待批准", review:"待审阅", confirmation:"待确认",
      running:"运行中", busy:"忙碌", background:"后台任务", canceling:"取消中", success:"未查看",
      error:"运行异常", canceled:"已取消", interrupted:"已中断", limit:"达到限制"};
    function link(id, title, project = false) {
      const href = project ? "/?project=" + id : "/c/" + id;
      const a = make("a", title);
      a.href = href;
      a.title = title;
      if (!project && id === currentSession) a.setAttribute("aria-current", "page");
      a.addEventListener("click", event => {
        if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        const native = list.querySelector(`a[href="${CSS.escape(href)}"]`);
        const router = window.__TSR_ROUTER__;
        if (native) { event.preventDefault(); native.click(); }
        else if (typeof router?.navigate === "function") {
          const route = project ? "/" : "/c/$cascadeId";
          if (!router.routesByPath?.[route]) return;
          event.preventDefault();
          router.navigate(project ? {to:route, search:{project:id}} : {to:route, params:{cascadeId:id}});
        }
      });
      return a;
    }
    function row(item, pin = "", last = false) {
      const line = make("div", "", "agy-side-row");
      line.append(link(item.id, item.title));
      const state = statusById.get(item.id);
      const badge = labels[state];
      if (state === "success") {
        const dot = make("span", "", "agy-side-unread");
        dot.setAttribute("role", "img");
        dot.setAttribute("aria-label", "未读");
        line.append(dot);
      } else if (["running", "busy", "background"].includes(state)) {
        const mark = make("span", "", state === "background" ? "agy-side-background" : "agy-side-running");
        mark.setAttribute("role", "img");
        mark.setAttribute("aria-label", badge);
        mark.title = badge;
        if (state === "background") {
          const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
          for (const [key, value] of Object.entries({viewBox:"0 0 16 16", width:"16", height:"16",
            fill:"none", stroke:"currentColor", "stroke-width":"1.5", "stroke-linecap":"round",
            "stroke-linejoin":"round", "aria-hidden":"true"})) svg.setAttribute(key, value);
          const path = document.createElementNS(svg.namespaceURI, "path");
          path.setAttribute("d", "M4 5l3 3-3 3M9 11h4");
          svg.append(path);
          mark.append(svg);
        } else {
          mark.append(make("i"), make("i"), make("i"), make("i"));
        }
        line.append(mark);
      } else if (badge) {
        const mark = make("small", badge);
        if (["reply", "approval", "review", "confirmation"].includes(state)) mark.dataset.tone = "waiting";
        line.append(mark);
      }
      if (last && !state) line.append(make("small", "上次打开"));
      if (pin) {
        const pinned = pin === "project" ? projectPins.has(item.id) : settings.sessions.includes(item.id);
        const button = action(pinned ? "−" : "+", () => pin === "project"
          ? save("project-session-pin", item.project, {session:item.id}) : save("sessions", item.id));
        button.className = "agy-side-pin";
        button.title = pin === "project" ? "在此项目置顶" : "全局置顶";
        button.setAttribute("aria-label", button.title + " " + item.title);
        button.setAttribute("aria-pressed", String(pinned));
        line.append(button);
      }
      return line;
    }
    const picker = sidebarPanel.querySelector(".agy-side-project");
    const projectKey = JSON.stringify(projects);
    if (picker.dataset.projectKey !== projectKey) {
      picker.replaceChildren(new Option("全部项目", ""), ...Object.entries(projects).filter(([id]) => id !== "unassigned")
        .toSorted((a, b) => a[1].localeCompare(b[1])).map(([id, title]) => new Option(title, id)));
      picker.dataset.projectKey = projectKey;
    }
    picker.value = sidebarProject;
    sidebarPanel.querySelector(".agy-side-limit").value = String(limit);
    const pinProject = sidebarPanel.querySelector(".agy-side-project-pin");
    pinProject.hidden = !sidebarProject;
    pinProject.textContent = (settings.projects.includes(sidebarProject) ? "取消置顶项目" : "置顶项目");
    const pinned = settings.sessions.map(id => byId.get(id)).filter(Boolean).map(item => row(item, "global"));
    for (const id of settings.projects.filter(id => projects[id])) {
      const line = make("div", "", "agy-side-row");
      const unpin = action("−", () => save("projects", id));
      unpin.className = "agy-side-pin";
      unpin.title = "取消置顶项目";
      unpin.setAttribute("aria-label", unpin.title + " " + projects[id]);
      line.append(link(id, projects[id], true), unpin);
      pinned.unshift(line);
    }
    const recent = sessions.filter(item => !sidebarProject || item.project === sidebarProject);
    const priority = item => projectPins.has(item.id) ? 0 : item.id === projectView.lastSession ? 1 : 2;
    if (sidebarProject) recent.sort((a, b) => priority(a) - priority(b));
    function fill(kind, title, count, children) {
      const section = sidebarPanel.querySelector(`[data-group="${kind}"]`);
      section.hidden = kind !== "recent" && !children.length;
      const toggle = section.querySelector(".agy-side-toggle");
      const body = section.lastElementChild;
      toggle.firstElementChild.textContent = title;
      toggle.title = title;
      toggle.lastElementChild.textContent = count ?? "";
      if (children.length === body.childElementCount &&
          children.every((child, index) => child.isEqualNode(body.children[index]))) return;
      const active = document.activeElement;
      const href = body.contains(active) ? active.closest(".agy-side-row")?.querySelector("a").getAttribute("href") : null;
      body.replaceChildren(...children);
      if (href) {
        const link = body.querySelector(`a[href="${CSS.escape(href)}"]`);
        const target = active.matches("button") ? link?.parentElement.querySelector(".agy-side-pin") : link;
        (target || toggle).focus({preventScroll:true});
      }
    }
    const dynamicTitle = unread.length ? (activity.running.length || activity.pending?.length ? "未读 / 进行中" : "未读") : "进行中";
    fill("activity", dynamicTitle, dynamic.length, dynamic.map(item => row(item)));
    fill("pinned", "已置顶", pinned.length, pinned);
    const shown = recent.slice(0, limit || undefined);
    const last = recent.find(item => item.id === projectView.lastSession);
    const openLast = sidebarPanel.querySelector(".agy-side-open-last");
    openLast.hidden = !last;
    const recentBody = sidebarPanel.querySelector("#agy-usage-sidebar-recent");
    recentBody.hidden = !(sidebarProject ? projectView.expanded ?? true : sessionStorage.getItem(recentBody.id) === "true");
    recentBody.previousElementSibling.firstElementChild.setAttribute("aria-expanded", String(!recentBody.hidden));
    fill("recent", projects[sidebarProject] || "最近会话", null, shown.length ? shown.map(item =>
      row(item, sidebarProject ? "project" : "global", item.id === projectView.lastSession && item.id !== currentSession))
      : [make("p", "暂无最近会话", "agy-side-empty")]);
  }

  state.render = ({ sessions, quotas, completed, preview = {}, activity = null, fileResult = null, sidebar, children = {}, display, displayReceipt, diagnostic }) => {
    if (displayReceipt?.id === displayChanges?.id && displayReceipt) {
      displayChanges = undefined;
      if (displayReceipt.error) state.displayNotice?.(displayReceipt.error);
    }
    if (display) Object.assign(state.display, displayDefaults, display, displayChanges?.patch);
    if (completed) state.finish?.(completed);
    if (fileResult) state.finishFileAction?.(fileResult);
    placeLaunchers();
    const visible = inputs();
    for (const [input, bar] of bars) {
      if (visible.includes(input)) continue;
      bar.usage.destroy();
      bar.remove();
      bars.delete(input);
    }
    visible.forEach((input, index) => {
      const currentModel = model(input);
      const windowMode = modelTrigger(input)?.dataset.contextWindow || "";
      const reading = sessions[index];
      const usage = reading?.id === conversation(input) && reading?.model === currentModel
        && reading.windowMode === windowMode ? reading.usage : {};
      const quota = quotas[currentModel];
      let bar = bars.get(input);
      if (!bar) {
        bar = makeBar();
        bars.set(input, bar);
      }
      placeBar(input, bar);
      const modelLimit = usage.model_limit ? value(usage.model_limit) + " Token" : "—";
      const limit = usage.context_limit || usage.model_limit;
      const windowLimit = limit ? capacity(limit) : "—";
      const context = usage.used != null
        ? compact.format(usage.used) + "/" + windowLimit
        : (usage.waiting_for_call ? (limit ? windowLimit + " · " : "") + "待读数" : windowLimit);
      const contextPercent = usage.context != null ? decimal(usage.context) + "%" : "";
      const period = (window, label) => {
        const bucket = quota?.buckets.find(item => item.window === window);
        if (!bucket || Date.parse(bucket.reset) <= Date.now()) return null;
        const remaining = bucket.remaining == null ? "—" : value(Math.round(bucket.remaining * 1000) / 10, "%");
        const reset = bucket.reset && !Number.isNaN(Date.parse(bucket.reset))
          ? " · 北京时间 " + time.format(new Date(bucket.reset)) + " 重置" : "";
        const low = Number.isFinite(bucket.remaining) && bucket.remaining <= .15 && Date.parse(bucket.reset) > Date.now();
        return {label:label + " " + remaining, reset: reset ? reset.split("北京时间 ")[1] : "暂无重置时间", low};
      };
      const stats=bar.usage.pills;
      const assign=(index,text,detail,expanded="")=>{
        const pill=stats[index];
        if (pill.text.textContent!==text) pill.text.textContent=text;
        if (pill.expanded && pill.expanded.textContent!==expanded) pill.expanded.textContent=expanded;
        const label = index === 4 ? detail.value : text + expanded + (pill.steps?.textContent || "");
        const accessible = label&&label!=="—" ? pill.name+"："+label : pill.name;
        if (pill.button.getAttribute("aria-label") !== accessible) pill.button.setAttribute("aria-label",accessible);
        pill.button.detail=detail;
      };
      const speed = usage.speed == null ? "" : decimal(usage.speed)+" tok/s";
      const roundsMeta = usage.compactions == null ? "" : " · 压缩 "+value(usage.compactions)+" 次";
      const rounds=usage.turns == null ? "暂无数据" : value(usage.turns)+" 轮 "+value(usage.steps)+" 步"+roundsMeta;
      const steps = usage.steps == null ? "" : " · "+compact.format(usage.steps)+" 步";
      if (stats[0].steps.textContent !== steps) stats[0].steps.textContent = steps;
      assign(0, usage.turns == null ? "— 轮" : compact.format(usage.turns)+" 轮", {
        title:"会话统计",value:rounds,rows:[
          ["对话轮数 / 步骤",usage.turns == null ? "暂无数据" : value(usage.turns)+" 轮 "+value(usage.steps)+" 步"],
          ["上下文压缩",usage.compactions == null ? "暂无数据" : value(usage.compactions)+" 次"],
          ["模型生成用时",duration(usage.model_seconds)],["工具调用用时",duration(usage.tool_seconds)],
          ["平均首 Token（TTFT）",usage.average_ttft == null ? "暂无数据" : decimal(usage.average_ttft)+" 秒"],
          ["最近输出速率",speed || "暂无数据"]
        ], speeds:usage.speed_history}, speed ? " · "+speed : "");
      assign(1, "命中 " + (usage.hit == null ? "—" : decimal(usage.hit) + "%"), {
        title:"Token 用量",tokens:{total:usage.total,hit:usage.hit,rows:[
          ["uncached","未缓存输入",usage.uncached],["cached","缓存读取",usage.cached],
          ["written","缓存写入",usage.written],["output","模型输出",usage.output]
        ]}}, usage.total == null ? "" : " · "+compact.format(usage.total)+" tok");
      const contextReading = [context, contextPercent].filter(Boolean).join(" · ");
      assign(2,contextPercent || (usage.waiting_for_call ? "待读数" : context),{
        title:"上下文",value:contextPercent || windowLimit,progress:usage.context,progressTone:usage.context >= 100 ? "warn" : "",
        rows:[["已用（调用估算）",usage.used == null ? "—" : value(usage.used)+" Token"],
          [usage.used == null ? "所选模型窗口" : "计算采用的窗口",limit ? value(limit)+" Token" : "—"],
          ...(usage.clamped && usage.call_limit ? [["本次调用记录上限",value(usage.call_limit)+" Token"]] : []),
          ...(usage.model_limit && limit !== usage.model_limit ? [["模型目录上限",modelLimit]] : []),
          ...(windowMode ? [["所选上下文模式",windowMode]] : []),
          ...(usage.breakdown||[]).map(group=>[({"System Prompt":"系统提示词","Tools":"工具定义","Chat Messages":"对话消息"})[group.name]||group.name||"上下文分组","≈"+compact.format(group.tokens)])],
        note:usage.used == null ? (usage.waiting_for_call ? "等待该模型产生上下文记录" : "暂无上下文记录")
          : (usage.call_model ? "最近一次调用 · "+usage.call_model : "")
            + (usage.before_compaction ? " · 压缩前读数，等待压缩后的调用记录"
              : usage.stale ? " · 上一条有效读数，下一条记录到达后更新" : "")
            + (usage.clamped ? " · 超出记录上限，按已用量计" : "")
            + (usage.model_limit ? "" : " · 暂未读取到模型窗口")
      }, contextPercent && usage.used != null && limit ? " · "+context : "");
      const periods=[period("5h","5h"),period("weekly","周")].filter(Boolean);
      stats[3].button.hidden=!periods.length;
      stats[3].button.toggleAttribute("data-low-quota", periods.some(item => item.low));
      assign(3,periods.map(item=>item.label).join(" · "),{
        title:"剩余额度",value:quota?.group||"",rows:periods.map(item=>[item.label, item.reset]),
        note:[quota?.stale_at ? "暂未同步 · 显示上次读数" : "",
          periods.some(item => item.low) ? "额度偏低 · " + periods.filter(item => item.low).map(item => item.label).join(" · ") : ""
        ].filter(Boolean).join(" · ")
      });
      const task = (reading?.id === conversation(input) && reading.usage?.task_progress) || {};
      const taskState = task.background ? "后台运行"
        : {running:"运行中",waiting:"待处理",idle:"会话空闲",success:"已完成",error:"异常",canceling:"正在停止",
           canceled:"已取消",interrupted:"已中断",limit:"达到限制"}[task.state] || "状态未记录";
      const planned = task.total > 0;
      const progress = planned ? 100 * task.done / task.total : null;
      const percent = planned ? value(Math.floor(progress), "%") : null;
      const badge = stats[4].button;
      badge.hidden = !planned;
      badge.toggleAttribute("data-measured", planned);
      badge.toggleAttribute("data-complete", progress === 100 && task.state === "success" && !task.background);
      badge.style.setProperty("--agy-usage-fraction", planned ? progress + "%" : "0%");
      const phase = {planning:"规划或复核",implementing:"实施"}[task.last_phase];
      assign(4,percent ? "任务 " + percent : taskState,{
        title:"任务进度",value:percent || taskState,progress,progressLabel:"任务清单进度",progressTone:progress === 100 ? "good" : "",
        rows:[["会话状态",taskState],
          ...(phase ? [["最近一次模型调用",phase]] : []),
          ...(planned ? [["已完成",value(task.done)+" / "+value(task.total)+" 项"],["进行中",value(task.in_progress)+" 项"]] : [])],
        items: task.items,
        note:task.source === "native" ? "按本轮 Antigravity 原生任务清单统计。"
          : "按本轮计划文件中的任务清单统计。"
      });
      stats[5].button.detail = {
        title:"会话用量",value:"",modelCompare:inSideQuestion(input),rows:[
          ["会话统计",rounds],["最近输出速率",speed || "—"],
          ["Token 用量",value(usage.total)+" tok"],["缓存命中",usage.hit == null ? "—" : decimal(usage.hit)+"%"],
          ["上下文",contextReading || "—"]
        ]
      };
      bar.usage.layout();
      bar.usage.paint();
      const fraction = Math.max(0, Math.min(100, usage.context || 0));
      bar.usage.ring.toggleAttribute("data-warning", usage.context >= 100);
      bar.usage.ring.style.setProperty("--agy-usage-fraction", fraction + "%");
    });
    updateHeader(sessions, preview, activity);
    updateSidebar(activity, sidebar);
    state.updateTaskOverviews?.({sessions, quotas, activity, children});
    if (diagnostic) {
      const reading = sessions.find(item => item.id === currentConversation()) || sessions[0];
      const quota = quotas[reading?.model];
      const usage = reading?.usage;
      const slot = [...bars.entries()].find(([input]) => conversation(input) === reading?.id && model(input) === reading?.model)?.[1];
      state.diagnostic = {...diagnostic, model:reading?.model, mount:Boolean(slot?.isConnected),
        quotaGroup:quota?.group, windows:quota?.buckets.map(({window, reset, remaining}) => ({window, reset, remaining})) || [],
        context:usage?.used != null
          ? {model:usage.call_model, stale:usage.stale, compaction:usage.before_compaction, limit:usage.context_limit}
          : null};
      state.refreshDiagnostic?.();
    }
  };
  state.remove = () => {
    clearPendingDashboard();
    projectEvents.abort();
    resetDrop();
    document.querySelector("[data-agy-project-notice]")?.remove();
    unreadCount = 0;
    paintUnreadTitle();
    window.removeEventListener("focus", paintUnreadTitle);
    window.removeEventListener("blur", paintUnreadTitle);
    document.removeEventListener("visibilitychange", paintUnreadTitle);
    state.dismiss?.();
    state.removeFileMenu?.();
    state.removeTaskOverviews?.();
    sidebarPanel?.remove();
    for (const bar of bars.values()) { bar.usage.destroy(); bar.remove(); }
    styles.remove();
    for (const button of launchers.values()) button.destroy();
    delete window[key];
  };
})();
