(() => {
  const state = window.__agyUsageStatus;
  if (!state || state.updateTaskOverviews) return;
  const lifecycle = new AbortController();
  const panels = new Map();
  const hostSelector = '[data-testid="overview-panel-host"]';
  const viewSelector = '[data-testid="conversation-view"][data-cascade-id]';
  const overviewButton = '[data-testid="toggle-overview-panel"]';
  const statusText = {running:"运行中", busy:"运行中", background:"后台运行", waiting:"待处理",
    reply:"待回复", approval:"待批准", review:"待审阅", confirmation:"待确认",
    canceling:"正在停止", canceled:"已取消", interrupted:"已中断", success:"已完成", error:"异常", limit:"达到限制", idle:"空闲"};
  const running = new Set(["running","busy","background","canceling"]);
  const waiting = new Set(["waiting","reply","approval","review","confirmation"]);
  const phaseNames = {planning:"规划", implementing:"执行", compaction:"上下文压缩", checkpoint:"检查点"};
  const formatter = new Intl.NumberFormat("zh-CN", {maximumFractionDigits:1});
  const timeFormat = new Intl.DateTimeFormat("zh-CN", {timeZone:"Asia/Shanghai", month:"2-digit", day:"2-digit", hour:"2-digit", minute:"2-digit", hour12:false});
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");
  let latest;
  let dialog;
  let toast;
  let toastTimer;
  let pin = localStorage.getItem("agy-usage:task-pinned") === "1";
  let motion = localStorage.getItem("agy-usage:task-motion") !== "0";

  function element(tag, text = "", className = "") {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  }
  function button(text, handler, className = "") {
    const control = element("button", text, className);
    control.type = "button";
    control.addEventListener("click", handler);
    return control;
  }
  function duration(seconds) {
    if (!Number.isFinite(seconds) || seconds < 0) return "—";
    if (seconds < 60) return formatter.format(seconds) + " 秒";
    const minutes = Math.floor(seconds / 60);
    return minutes >= 60 ? Math.floor(minutes / 60) + " 小时 " + (minutes % 60) + " 分"
      : minutes + " 分 " + Math.floor(seconds % 60) + " 秒";
  }
  function date(value) {
    const time = new Date(typeof value === "number" ? value * 1000 : value);
    return value && Number.isFinite(+time) ? timeFormat.format(time) : "";
  }
  function toastMessage(text) {
    if (lifecycle.signal.aborted) return;
    if (!toast) {
      toast = element("p", "", "agy-usage-toast");
      toast.setAttribute("role", "status");
    }
    toast.textContent = text;
    if (!toast.isConnected) document.body.append(toast);
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toast.remove(), 3200);
  }
  function contextFor(host) {
    const view = host.firstElementChild?.querySelector(viewSelector);
    const id = view?.dataset.cascadeId;
    const session = latest?.sessions.find(item => item.id === id);
    return {id, usage:session?.usage || {}, quota:latest?.quotas[session?.model],
      accountChildren:latest?.children[id] || [],
      pending:latest?.activity?.pending?.find(item => item.id === id),
      title:session?.title
        || document.querySelector('[data-testid="conversation-row-sidebar"] a[href="/c/' + CSS.escape(id || "") + '"]')?.parentElement?.querySelector("span.truncate")?.textContent || document.title};
  }
  function findOverviewButton(host) {
    const bounds = host.getBoundingClientRect();
    const candidates = [...document.querySelectorAll(overviewButton)];
    return candidates.find(control => {
      const rect = control.getBoundingClientRect();
      return rect.width && rect.left >= bounds.left && rect.right <= bounds.right + 1 &&
        rect.bottom <= bounds.top + 1 && bounds.top - rect.bottom < 100;
    }) || (candidates.length === 1 ? candidates[0] : null);
  }
  function nativeOverview(host) {
    return [...host.children].slice(1).find(child =>
      child.matches('[data-testid="overview-panel-host-overlay"], [data-testid="overview-panel-host-docked"]') ||
      (!child.matches('[data-testid="overview-panel-overlay-backdrop"], [data-agy-task-dock]') &&
        !child.querySelector('[data-testid="overview-panel-settled-sentinel"]') && child.childElementCount > 0 &&
        child.offsetWidth >= 160));
  }
  function jump(item) {
    const href = "/c/" + item.id;
    const router = window.__TSR_ROUTER__;
    const originView = item.host?.firstElementChild?.querySelector(viewSelector);
    if (originView?.dataset.cascadeId !== item.id && location.pathname !== href) {
      const native = document.querySelector('[data-testid="conversation-row-sidebar"] a[href="' + CSS.escape(href) + '"]');
      if (native) native.click();
      else if (router?.routesByPath?.["/c/$cascadeId"] && typeof router.navigate === "function") {
        Promise.resolve(router.navigate({to:"/c/$cascadeId", params:{cascadeId:item.id}})).catch(() => toastMessage("暂时无法打开会话"));
      } else {
        location.assign(href);
        return;
      }
    }
    if (!Number.isInteger(item.turn)) return;
    const until = performance.now() + 4800;
    function seek() {
      if (lifecycle.signal.aborted) return;
      const view = document.querySelector(viewSelector.slice(0, -1) + '="' + CSS.escape(item.id) + '"]');
      const exact = Number.isInteger(item.step) && view?.querySelector('[data-step-index="' + item.step + '"]');
      if (exact) { exact.scrollIntoView({block:"center"}); return; }
      const turn = Number.isInteger(item.ordinal) && view?.querySelector('[data-testid="conversation-navigator-turn"][data-turn-index="' + item.ordinal + '"]');
      if (turn) { turn.click(); return; }
      const anchor = view?.querySelector('[data-step-index="' + item.turn + '"]');
      if (anchor) { anchor.scrollIntoView({block:"center"}); return; }
      if (performance.now() < until) setTimeout(seek, 110);
      else toastMessage("已打开会话，宿主暂时无法定位到该轮。");
    }
    setTimeout(seek, 80);
  }
  function conversationLink(item, text) {
    const link = element("a", text, "agy-task-link");
    link.href = "/c/" + item.id;
    link.addEventListener("click", event => {
      if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      dialog?.close();
      jump(item);
    });
    return link;
  }

  const points = Array.from({length:72}, (_, i) => {
    const y = 1 - 2 * (i + 0.5) / 72;
    const radial = Math.sqrt(1 - y * y);
    const angle = i * Math.PI * (3 - Math.sqrt(5));
    return [radial * Math.cos(angle), y, radial * Math.sin(angle)];
  });
  function particleOrb(canvas, content) {
    const ctx = canvas.getContext("2d");
    if (!ctx) return {update(){}, remove(){}};
    let frame = 0, last = 0, angle = 0.4, visible = false, live = false, skipped = false, color;
    function paint() {
      const ratio = Math.min(window.devicePixelRatio || 1, 2);
      const size = 42 * ratio;
      if (canvas.width !== Math.round(size)) canvas.width = canvas.height = Math.round(size);
      ctx.clearRect(0, 0, size, size);
      ctx.fillStyle = color || getComputedStyle(canvas).color;
      const sine = Math.sin(angle), cosine = Math.cos(angle), radius = size * 0.37;
      for (const [x, y, z] of points) {
        const front = z * cosine - x * sine;
        const perspective = 1 + front * 0.14;
        ctx.globalAlpha = 0.2 + (front + 1) * 0.37;
        ctx.beginPath();
        ctx.arc(size / 2 + (x * cosine + z * sine) * radius * perspective, size / 2 + y * radius * perspective,
          ratio * (0.85 + (front + 1) * 0.46), 0, Math.PI * 2);
        ctx.fill();
      }
    }
    const active = () => motion && live && visible && !content.hidden && !skipped && !document.hidden && !reduced.matches;
    function tick(now) {
      frame = 0;
      if (!active()) return;
      if (now - last >= 45) {
        angle += last ? Math.min(now - last, 90) * 0.0011 : 0;
        paint();
        last = now;
      }
      frame = requestAnimationFrame(tick);
    }
    function wake() {
      if (frame) cancelAnimationFrame(frame);
      frame = 0;
      last = 0;
      color = getComputedStyle(canvas).color;
      if (visible && !skipped && !document.hidden) paint();
      if (active()) frame = requestAnimationFrame(tick);
    }
    const listeners = new AbortController();
    for (const [target, event] of [[document,"visibilitychange"], [reduced,"change"]]) {
      target.addEventListener(event, wake, {signal:listeners.signal});
    }
    const observer = new IntersectionObserver(([entry]) => {visible = entry.isIntersecting; wake();});
    observer.observe(canvas);
    content.addEventListener("contentvisibilityautostatechange", event => {
      skipped = event.skipped;
      wake();
    }, {signal:listeners.signal});
    return {update(next){live = next; wake();}, remove(){observer.disconnect(); listeners.abort(); cancelAnimationFrame(frame);}};
  }

  function infoRow(label, value, className = "") {
    const row = element("div", "", "agy-task-row " + className);
    row.append(typeof label === "string" ? element("span", label) : label);
    if (value) row.append(element("small", value));
    return row;
  }
  function details(label, storage, defaultOpen = false) {
    const section = element("details");
    const heading = element("summary");
    const title = element("span", label);
    const summary = element("small");
    const body = element("div", "", "agy-task-section");
    heading.append(title, summary);
    section.append(heading, body);
    section.open = localStorage.getItem(storage) === null ? defaultOpen : localStorage.getItem(storage) === "1";
    section.addEventListener("toggle", () => localStorage.setItem(storage, section.open ? "1" : "0"));
    return {section, summary, body};
  }
  function mountPanel(host) {
    const root = element("section", "", "agy-task-panel");
    root.setAttribute("data-agy-task-panel", "");
    root.setAttribute("aria-label", "任务概览");
    const bar = element("header", "", "agy-task-panel-header");
    const collapse = button("任务概览", () => {
      content.hidden = !content.hidden;
      collapse.setAttribute("aria-expanded", String(!content.hidden));
      collapse.textContent = content.hidden ? collapse.title : "任务概览";
      localStorage.setItem("agy-usage:task-collapsed", content.hidden ? "1" : "0");
      orb.update(panel.live);
    }, "agy-task-collapse");
    const pinButton = button("固定", () => {
      pin = !pin;
      localStorage.setItem("agy-usage:task-pinned", pin ? "1" : "0");
      const native = findOverviewButton(host);
      if (pin && native?.getAttribute("aria-pressed") === "true") native.click();
      if (!pin && native?.getAttribute("aria-pressed") === "false") native.click();
      syncPanels();
    }, "agy-task-icon");
    pinButton.title = "在窄窗固定任务概览";
    const motionButton = button("动效", () => {
      motion = !motion;
      localStorage.setItem("agy-usage:task-motion", motion ? "1" : "0");
      for (const item of panels.values()) {
        item.motionButton.setAttribute("aria-pressed", String(motion));
        item.orb.update(item.live);
      }
    }, "agy-task-icon");
    motionButton.title = "粒子球动效";
    motionButton.setAttribute("aria-pressed", String(motion));
    const content = element("div", "", "agy-task-content");
    content.id = "agy-task-content-" + crypto.randomUUID();
    content.hidden = localStorage.getItem("agy-usage:task-collapsed") === "1";
    collapse.setAttribute("aria-expanded", String(!content.hidden));
    collapse.setAttribute("aria-controls", content.id);
    bar.append(collapse, motionButton, pinButton);

    const lead = element("div", "", "agy-task-lead");
    const canvas = element("canvas");
    canvas.setAttribute("aria-hidden", "true");
    const labels = element("div");
    const status = element("strong");
    const current = element("p");
    labels.append(status, current);
    const percent = element("strong", "", "agy-task-percent");
    lead.append(canvas, labels, percent);
    const meter = element("progress", "", "agy-task-meter");
    meter.max = 20;
    meter.setAttribute("aria-label", "本轮清单进度");
    const checklist = details("任务清单", "agy-usage:task-checklist", true);
    const activity = details("最近活动", "agy-usage:task-activity", false);
    const children = details("子智能体", "agy-usage:task-children");
    const quota = details("当前额度", "agy-usage:task-quota");
    const tools = element("div", "", "agy-task-tools");
    for (const [key, label] of [["search","搜索"],["bookmarks","书签"],["outputs","产出"],["usage","用量"]]) {
      tools.append(button(label, event => openLibrary(key, contextFor(host), event.currentTarget), "agy-task-tool"));
    }
    content.append(lead, meter, checklist.section, activity.section, children.section, quota.section, tools);
    root.append(bar, content);
    const orb = particleOrb(canvas, content);
    const panel = {root, orb, live:false, motionButton, dock:null, key:"", remove(){orb.remove(); root.remove(); this.dock?.remove();}};
    function paint(context) {
      const task = context.usage.task_progress || {};
      const jobs = context.accountChildren;
      const live = jobs.filter(job => running.has(job.state)).length;
      const pending = jobs.filter(job => waiting.has(job.state)).length;
      const done = jobs.filter(job => job.state === "success").length;
      const tools = task.activity || [];
      const sessionState = context.pending?.state || (task.background ? "background" : task.state);
      const jobStatus = pending ? "子智能体待处理" : live ? "子智能体运行中" : "";
      const overall = waiting.has(sessionState) ? statusText[sessionState] : pending ? jobStatus
        : running.has(sessionState) ? statusText[sessionState] : jobStatus || statusText[sessionState] || "暂无活动";
      const activeTool = tools.find(item => item.state === "running");
      const currentItem = task.items?.find(item => item.state === "in_progress");
      const measured = Number.isInteger(task.done) && task.total > 0;
      const fraction = measured ? task.done / task.total : null;
      status.textContent = overall;
      const age = running.has(sessionState) && task.started ? duration(Date.now() / 1000 - task.started) : "";
      current.textContent = activeTool ? activeTool.summary || activeTool.name : currentItem?.title
        || (task.last_phase && running.has(sessionState) ? phaseNames[task.last_phase] : "") || age;
      current.hidden = !current.textContent;
      percent.textContent = measured ? Math.floor(100 * fraction) + "%" : "";
      meter.hidden = !measured;
      if (measured) {
        meter.value = fraction * 20;
        meter.setAttribute("aria-valuetext", `清单已完成 ${task.done} / ${task.total} 项`);
      }
      root.dataset.tone = waiting.has(sessionState) || pending ? "waiting"
        : sessionState === "error" ? "error" : sessionState === "success" && !live ? "complete" : "live";
      panel.live = running.has(sessionState) || live > 0;
      orb.update(panel.live);
      collapse.title = measured ? overall + " · 清单 " + percent.textContent : overall;
      collapse.textContent = content.hidden ? collapse.title : "任务概览";
      checklist.section.hidden = !measured;
      checklist.summary.textContent = measured ? task.done + " / " + task.total : "";
      checklist.body.replaceChildren(...(task.items || []).map(item =>
        infoRow(item.title, {done:"完成",in_progress:"进行中",pending:"待开始"}[item.state], item.state === "done" ? "agy-task-done" : "")));
      activity.section.hidden = !tools.length;
      activity.summary.textContent = tools.length ? "最近 " + tools.length + " 项" : "";
      activity.body.replaceChildren(...tools.map(item => infoRow(item.summary || item.name,
        item.state === "running" ? "执行中" : item.state === "error" ? "未成功" : duration(item.seconds))));
      children.section.hidden = !jobs.length;
      children.summary.textContent = [[live,"运行"],[pending,"待处理"],[done,"完成"]]
        .filter(([n]) => n).map(([n, label]) => n + " " + label).join(" · ") || jobs.length + " 个";
      const ordered = [...jobs].sort((a, b) => Number(waiting.has(b.state)) - Number(waiting.has(a.state)) ||
        Number(running.has(b.state)) - Number(running.has(a.state)));
      children.body.replaceChildren(...ordered.map(item => {
        const link = conversationLink({...item, host}, item.title);
        if (item.modified) link.title = "最近活动 " + date(item.modified);
        return infoRow(link, statusText[item.state] || "状态未知");
      }));
      const buckets = context.quota?.buckets || [];
      quota.section.hidden = !buckets.length;
      quota.summary.textContent = buckets.map(bucket => (bucket.window === "weekly" ? "周 " : "5h ") +
        (bucket.remaining == null ? "—" : formatter.format(bucket.remaining * 100) + "%")).join(" · ");
      quota.summary.title = context.quota?.group || "";
      quota.body.replaceChildren(...buckets.map(bucket => {
        const title = bucket.window === "weekly" ? "周额度" : "5 小时";
        const remaining = bucket.remaining == null ? "—" : formatter.format(bucket.remaining * 100) + "%";
        return infoRow(title + "  " + remaining, bucket.reset ? date(bucket.reset) + " 重置" : "");
      }));
    }
    panel.update = context => {
      pinButton.textContent = pin ? "取消固定" : "固定";
      pinButton.setAttribute("aria-pressed", String(pin));
      const next = JSON.stringify([context.id,context.usage.task_progress,context.quota,context.accountChildren,context.pending]);
      if (next === panel.key) return;
      panel.key = next;
      paint(context);
    };
    return panel;
  }

  function syncPanels() {
    for (const [host, panel] of panels) {
      if (!host.isConnected) { panel.remove(); panels.delete(host); }
    }
    for (const host of document.querySelectorAll(hostSelector)) {
      const context = contextFor(host);
      const native = nativeOverview(host);
      let panel = panels.get(host);
      if (!context.id || (!native && !pin)) {
        if (panel) { panel.remove(); panels.delete(host); }
        continue;
      }
      if (!panel) { panel = mountPanel(host); panels.set(host, panel); }
      if (native && !pin) {
        const list = native.querySelector('[class~="overflow-y-auto"]') || native.firstElementChild || native;
        if (panel.root.parentElement !== list) list.prepend(panel.root);
        panel.dock?.remove();
        panel.dock = null;
      } else {
        if (!panel.dock) {
          panel.dock = element("aside");
          panel.dock.setAttribute("data-agy-task-dock", "");
          host.append(panel.dock);
        }
        if (panel.root.parentElement !== panel.dock) panel.dock.append(panel.root);
      }
      panel.update(context);
    }
  }
  function syncTurnMetrics(sessions) {
    const active = new Set();
    for (const view of document.querySelectorAll(viewSelector)) {
      const reading = sessions.find(item => item.id === view.dataset.cascadeId);
      if (!reading?.usage.turn_metrics?.length) continue;
      const anchors = new Map([...view.querySelectorAll("[data-step-list] > [data-step-index]")]
        .map(anchor => [Number(anchor.dataset.stepIndex), anchor]));
      for (const turn of reading.usage.turn_metrics) {
        const anchor = anchors.get(turn.response);
        if (!anchor) continue;
        let details = anchor.nextElementSibling;
        if (!details?.classList.contains("agy-turn-metrics")) {
          details = element("details", "", "agy-turn-metrics");
          anchor.after(details);
        }
        active.add(details);
        const signature = JSON.stringify(turn);
        if (details.dataset.reading === signature) continue;
        details.dataset.reading = signature;
        const money = turn.usd == null ? "—" : "$" + turn.usd.toLocaleString("zh-CN", {maximumFractionDigits: 4});
        const hit = turn.input ? formatter.format(100 * turn.cached / turn.input) + "%" : "—";
        const caption = ["本轮统计", turn.elapsed != null && duration(turn.elapsed), formatter.format(turn.tokens) + " Token"].filter(Boolean);
        const summary = element("summary", caption.join(" · "));
        const list = element("dl");
        for (const [label, reading] of [
          ["到最后一条回复", duration(turn.elapsed)], ["模型累计生成", duration(turn.model_seconds)],
          ["工具累计用时", duration(turn.tool_seconds)], ["平均首 Token", duration(turn.ttft)],
          ["缓存读取 / 命中", formatter.format(turn.cached) + " / " + hit], ["API 参考费用", money]
        ]) list.append(element("dt", label), element("dd", reading));
        details.replaceChildren(summary, list);
      }
    }
    for (const details of document.querySelectorAll(".agy-turn-metrics")) {
      if (!active.has(details)) details.remove();
    }
  }
  state.updateTaskOverviews = payload => { latest = payload; syncPanels(); syncTurnMetrics(payload.sessions); };
  state.openUsageConversation = id => jump({id});
  state.openTaskOverview = input => {
    const host = input.closest(hostSelector);
    if (!host || !contextFor(host).id) return false;
    if (!pin && !nativeOverview(host)) {
      const toggle = findOverviewButton(host);
      if (!toggle) return false;
      if (toggle.getAttribute("aria-pressed") !== "true") toggle.click();
    }
    syncPanels();
    panels.get(host)?.root.scrollIntoView({block:"nearest"});
    return true;
  };

  let openNativeSearch = false;
  function openLibrary(view, context, opener, nativeSearch = false) {
    dialog?.close();
    const popup = element("dialog");
    popup.setAttribute("data-agy-task-library", "");
    popup.setAttribute("aria-label", "会话工作台");
    const headline = element("header");
    const tools = element("div", "", "agy-task-library-actions");
    let findByTitle = false;
    if (nativeSearch) {
      tools.append(button("按标题查找", () => {
        findByTitle = true;
        popup.close();
      }));
    }
    tools.append(button("关闭", () => popup.close()));
    headline.append(element("strong", nativeSearch ? "全文搜索" : "会话工作台"), tools);
    const nav = element("nav");
    nav.setAttribute("aria-label", "会话工作台页面");
    nav.setAttribute("role", "tablist");
    const body = element("div", "", "agy-task-library-body");
    body.setAttribute("role", "tabpanel");
    body.tabIndex = 0;
    const notice = element("p", "", "agy-task-notice");
    notice.setAttribute("role", "status");
    const content = element("div");
    body.append(notice, content);
    popup.append(headline, nav, body);
    document.body.append(popup);
    dialog = popup;
    let generation = 0;
    let pending = false;
    const panels = new Map();
    const tabPrefix = "agy-workspace-" + crypto.randomUUID();
    for (const [key, label] of [["search","历史搜索"],["bookmarks","轮次书签"],["outputs","任务产出"],["usage","耗时与用量"]]) {
      const control = button(label, () => show(key));
      control.id = tabPrefix + "-" + key;
      control.setAttribute("role", "tab");
      nav.append(control);
      panels.set(key, control);
    }
    nav.addEventListener("keydown", event => {
      const controls = [...panels.values()];
      const index = controls.indexOf(event.target);
      if (index === -1) return;
      const next = {ArrowLeft:(index + controls.length - 1) % controls.length,
        ArrowRight:(index + 1) % controls.length, Home:0, End:controls.length - 1}[event.key];
      if (next == null) return;
      event.preventDefault();
      for (const [i, control] of controls.entries()) control.tabIndex = next === i ? 0 : -1;
      controls[next].focus();
    });
    async function request(action, fields, draw) {
      if (pending) { notice.textContent = "正在读取本机记录，请稍候。"; return; }
      const ticket = generation;
      pending = true;
      notice.textContent = "正在读取本机记录…";
      try {
        const result = await state.sendLocalAction?.(action, fields);
        if (ticket !== generation || !popup.open) return;
        notice.textContent = result?.error || (!result ? "本机读取服务暂不可用" : "");
        if (result && !result.error) draw(result);
      } finally {
        pending = false;
        if (ticket !== generation && popup.open && activeView !== "search") loadView(activeView);
      }
    }
    let activeView = view;
    function savedBookmark(item, target, initial = "") {
      const form = element("form", "", "agy-task-inline-form");
      const input = element("input");
      input.placeholder = "书签名称";
      input.maxLength = 100;
      input.required = true;
      input.value = initial;
      input.setAttribute("aria-label", "书签名称");
      const save = element("button", "保存");
      save.type = "submit";
      form.append(input, save);
      form.addEventListener("submit", event => {
        event.preventDefault();
        request("bookmark-save", {conversation:item.id, turn:item.turn, label:input.value, title:item.title}, response => {
          if (activeView === "bookmarks") drawBookmarks(response);
          else { form.remove(); notice.textContent = "已保存书签"; }
        });
      });
      target.append(form);
    }
    function resultList(results, list) {
      list.replaceChildren();
      for (const item of results) {
        const row = element("article", "", "agy-task-result");
        const title = element("div", "", "agy-task-result-heading");
        title.append(conversationLink(item, item.label || item.title || "打开会话"),
          element("small", [item.kind, Number.isInteger(item.ordinal) ? "第 " + (item.ordinal + 1) + " 轮" : "", date(item.date)].filter(Boolean).join(" · ")));
        if (Number.isInteger(item.turn) && !item.label) {
          title.append(button("书签", () => { if (!row.querySelector("form")) savedBookmark(item, row); }));
        }
        if (item.label) {
          title.append(button("删除", () => request("bookmark-save", {
            conversation:item.id, turn:item.turn, label:""
          }, drawBookmarks)));
        }
        row.append(title);
        if (item.snippet || (item.label && item.title)) row.append(element("p", item.snippet || item.title));
        list.append(row);
      }
    }
    function drawBookmarks(response) {
      content.querySelector(".agy-task-bookmarks")?.remove();
      const list = element("div", "", "agy-task-bookmarks");
      resultList(response.bookmarks || [], list);
      if (!list.children.length) list.append(element("p", "暂无轮次书签", "agy-task-empty"));
      content.append(list);
    }
    function searchView() {
      const form = element("form", "", "agy-task-search-form");
      const input = element("input");
      input.type = "search";
      input.placeholder = "搜索历史提问、回复、代码或命令";
      input.setAttribute("aria-label", "搜索关键词");
      input.maxLength = 160;
      input.required = true;
      const scope = element("select");
      scope.setAttribute("aria-label", "搜索范围");
      scope.append(new Option("全部会话", ""));
      if (context.id) scope.append(new Option("当前会话", context.id));
      const submit = element("button", "搜索");
      submit.type = "submit";
      const result = element("div");
      form.append(input, scope, submit);
      form.addEventListener("submit", event => {
        event.preventDefault();
        request("transcript-search", {query:input.value.trim(), conversation:scope.value}, response => {
          resultList(response.results || [], result);
          notice.textContent = response.limited ? "显示最近 60 条匹配结果。" :
            response.results.length ? "找到 " + response.results.length + " 条记录" : "未找到匹配记录。";
        });
      });
      content.append(form, result);
      input.focus();
    }
    function loadView(key) {
      if (key === "bookmarks") {
        request("bookmarks", {}, drawBookmarks);
      } else if (key === "outputs") {
        request("conversation-outputs", {conversation:context.id}, ({outputs, current_turn}) => {
          const heading = element("h3", "交付核对");
          const controls = element("div", "", "agy-delivery-head");
          const scope = element("select");
          scope.setAttribute("aria-label", "交付范围");
          scope.append(new Option("本轮", "current", false, current_turn != null),
                       new Option("全部会话", "all", false, current_turn == null));
          scope.options[0].disabled = current_turn == null;
          controls.append(heading, scope);
          const list = element("div");
          content.append(controls, list);
          const categories = [["reports","报告"],["data","数据"],["code","代码"],
            ["evidence","验证与发布文件"],["other","其他产物"]];
          function drawDelivery() {
            const current = scope.value === "current";
            const items = current ? outputs.filter(item => item.current) : outputs;
            list.replaceChildren();
            for (const [category, label] of categories) {
              const matching = items.filter(item => (item.category || "other") === category);
              if (!matching.length) continue;
              const section = element("section", "", "agy-delivery-section");
              section.append(element("h4", label + " " + matching.length));
              for (const item of matching) {
                const evidence = current ? item.current : item;
                const file = button(item.name, async () => {
                  const outcome = await state.sendLocalAction?.("open", {path:item.path});
                  if (outcome?.error && popup.open) notice.textContent = outcome.error;
                }, "agy-task-link");
                file.setAttribute("data-file-uri", "file:///" + item.path.replaceAll("\\","/").split("/")
                  .map((part, i) => i ? encodeURIComponent(part) : part).join("/"));
                file.title = item.path;
                const row = element("article", "", "agy-task-result");
                const details = element("div", "", "agy-delivery-details");
                details.append(element("span", [evidence.source, date(item.modified)].filter(Boolean).join(" · ")));
                if (Number.isInteger(evidence.turn)) {
                  details.append(button("定位原轮次", () => {
                    popup.close();
                    jump({id:context.id, turn:evidence.turn, ordinal:evidence.ordinal, step:evidence.step});
                  }, "agy-delivery-origin"));
                }
                row.append(file, details);
                section.append(row);
              }
              list.append(section);
            }
            if (!items.length) list.append(element("p", current ? "本轮暂无可核对的文件" : "本机会话暂无可核对的文件", "agy-task-empty"));
          }
          scope.addEventListener("change", drawDelivery);
          drawDelivery();
        });
      } else if (key === "usage") {
        request("model-breakdown", {conversation:context.id}, ({models, errors}) => {
          const usage = context.usage || {};
          const times = element("div", "", "agy-task-time");
          times.append(infoRow("模型累计生成", duration(usage.model_seconds)), infoRow("工具累计用时", duration(usage.tool_seconds)),
            infoRow("平均首 Token", duration(usage.average_ttft)), infoRow("已记录调用异常", String(errors)));
          content.append(times);
          if (!models.length) content.append(element("p", "暂无可归因的模型调用。", "agy-task-empty"));
          for (const model of models) {
            const row = element("article", "", "agy-task-result");
            row.append(infoRow(model.model, model.phase ? phaseNames[model.phase] || "未标记" : "直接调用"),
              element("p", formatter.format(model.tokens) + " Token · " + model.calls + " 次 · " + duration(model.seconds)
                + (model.usd == null ? " · 暂无参考价" : " · US$" + model.usd.toFixed(3))));
            content.append(row);
          }
        });
      }
    }
    function show(key) {
      activeView = key;
      generation++;
      for (const [name, control] of panels) {
        control.setAttribute("aria-selected", String(name === key));
        control.tabIndex = name === key ? 0 : -1;
      }
      body.setAttribute("aria-labelledby", panels.get(key).id);
      notice.textContent = "";
      content.replaceChildren();
      if (key === "search") searchView();
      else {
        if (key === "bookmarks" && context.id) {
          content.append(button("给当前会话轮次添加书签", event => {
            if (content.querySelector(".agy-task-turn-select")) return;
            const trigger = event.currentTarget;
            request("conversation-outputs", {conversation:context.id}, ({turns}) => {
              if (!turns.length) { notice.textContent = "本机会话尚无可读取的轮次。"; return; }
              const select = element("select", "", "agy-task-turn-select");
              select.setAttribute("aria-label", "选择轮次");
              select.append(...turns.map((item, i) => new Option(
                (Number.isInteger(item.ordinal) ? "第 " + (item.ordinal + 1) + " 轮 · " : "") + item.title, String(i))));
              const box = element("div");
              const pick = button("添加", () => {
                box.replaceChildren();
                const item = turns[Number(select.value)];
                savedBookmark({...item, id:context.id, title:context.title}, box, item.title);
              });
              trigger.after(select, pick, box);
              select.focus();
            });
          }));
        }
        loadView(key);
      }
    }
    popup.addEventListener("close", () => {
      generation++;
      if (dialog === popup) dialog = null;
      popup.remove();
      if (opener?.isConnected) {
        if (findByTitle) {
          openNativeSearch = true;
          try { opener.click(); }
          finally { openNativeSearch = false; }
        } else opener.focus();
      }
    }, {once:true});
    popup.showModal();
    show(view);
    if (view === "search") content.querySelector("input").focus();
    else panels.get(view).focus();
  }
  state.openTaskSearch = (opener, nativeSearch = false) => {
    const host = [...document.querySelectorAll(hostSelector)].find(node => node.querySelector(viewSelector));
    openLibrary("search", host ? contextFor(host) : {}, opener, nativeSearch);
  };
  document.addEventListener("click", event => {
    const control = event.target.closest?.('[data-testid="sidebar-search-button"]');
    if (!control || openNativeSearch || !state.sendLocalAction) return;
    event.preventDefault();
    event.stopPropagation();
    state.openTaskSearch(control, true);
  }, {capture:true, signal:lifecycle.signal});
  state.installTaskOverview = css => {
    for (const stale of document.querySelectorAll("[data-agy-task-style]")) stale.remove();
    const style = element("style", css);
    style.setAttribute("data-agy-task-style", "");
    document.head.append(style);
  };
  state.removeTaskOverviews = () => {
    lifecycle.abort();
    for (const panel of panels.values()) panel.remove();
    for (const details of document.querySelectorAll(".agy-turn-metrics")) details.remove();
    dialog?.close();
    clearTimeout(toastTimer);
    toast?.remove();
    document.querySelector("[data-agy-task-style]")?.remove();
  };
})();
