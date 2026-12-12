(() => {
  const state = window.__agyUsageStatus;
  const native = window.electronNative;
  if (!state || state.removeFileMenu || typeof native?.showContextMenu !== "function") return;

  const events = new AbortController();
  const drivePath = /^[A-Za-z]:[\\/]/;
  const linkSelector = 'a[href], button[data-file-uri], [role="link"][data-file-uri]';
  const referenceSelector = 'button[data-uri], [role="button"][data-uri]';
  const scopeSelector = '[data-testid="conversation-view"], [data-testid="overview-panel-host"], [data-agy-task-library]';
  let pending;
  let actionId = 0;
  let menuId = 0;
  let toast;
  let toastTimer;
  let dismissMenu;

  function fileLink(href) {
    if (!drivePath.test(href) && !/^file:\/\//i.test(href)) return null;
    try {
      let path = href.replaceAll("\\", "/");
      let fragment = "";
      if (!drivePath.test(href)) {
        const url = new URL(href);
        if (url.host) return null;
        path = decodeURIComponent(url.pathname).replace(/^\/([a-z]:\/)/i, "$1");
        fragment = url.hash.slice(1);
      }
      if (drivePath.test(path)) {
        const line = path.match(/:(\d+)(?::\d+)?$/);
        if (line) path = path.slice(0, line.index);
        return {path, fragment: fragment || (line ? "L" + line[1] : "")};
      }
    } catch {
      return null;
    }
    return null;
  }

  function showError(message) {
    clearTimeout(toastTimer);
    if (!toast) {
      toast = document.createElement("div");
      toast.setAttribute("role", "status");
      toast.className = "agy-usage-toast";
    }
    if (!toast.isConnected) document.body.append(toast);
    toast.textContent = message;
    toastTimer = setTimeout(() => toast.remove(), 4500);
  }

  function request(action, file) {
    if (pending) return Promise.resolve({error: "请先完成上一个操作。"});
    return new Promise(resolve => {
      const id = ++actionId;
      pending = {id, resolve};
      state.fileAction = {id, action, ...file};
      // The Save As dialog can stay open while the user chooses a destination.
      if (action !== "save") {
        const timeout = AbortSignal.timeout(action === "update-install" ? 120000 : action === "inspect" ? 10000 : 30000);
        const listener = () => state.finishFileAction({id, error: "本机服务未响应，请确认操作结果后重试。"});
        pending.cleanup = () => timeout.removeEventListener("abort", listener);
        timeout.addEventListener("abort", listener, {once:true});
      }
    });
  }
  state.sendLocalAction = request;

  state.finishFileAction = result => {
    if (result.id !== pending?.id) return;
    const {resolve, cleanup} = pending;
    pending = undefined;
    cleanup?.();
    state.fileAction = null;
    resolve(result);
  };

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      showError("无法写入剪贴板，请确认 Antigravity 窗口处于前台。");
    }
  }

  async function run(action, file) {
    const result = await request(action, file);
    if (events.signal.aborted) return;
    if (result.error) showError(result.error);
    else if (action === "copy") await copyText(result.text);
  }

  function chooseAction(items, trigger, x, y) {
    if (!HTMLElement.prototype.showPopover) return native.showContextMenu(items);
    return new Promise(resolve => {
      const host = trigger.closest("dialog[open]") || document.body;
      const menu = document.createElement("div");
      // 两个 popover 都必须是 manual：auto 的 popover 会在子菜单上按下指针时先做
      // light dismiss（关掉主菜单 → 连子菜单一起移除），点击就永远到不了按钮。
      menu.popover = "manual";
      menu.setAttribute("data-agy-file-menu", "");
      menu.setAttribute("role", "menu");
      menu.setAttribute("aria-label", "链接操作");
      const previous = document.activeElement;
      const owners = new WeakMap();
      let submenu;
      let submenuOwner;
      let openTimer = 0;
      let closeTimer = 0;
      const dropSub = () => {
        clearTimeout(openTimer);
        clearTimeout(closeTimer);
        submenu?.remove();
        submenu = undefined;
        submenuOwner = undefined;
      };
      // 指针从主项移到子菜单要跨过 2px 缝隙，Chrome 有时先派发子菜单的 pointerenter、
      // 再派发主菜单的 pointerleave，收起定时器就被重新排上了。所以到点先看真实悬停状态。
      const settleDrop = () => {
        if (menu.matches(":hover") || submenu?.matches(":hover")) {
          closeTimer = setTimeout(settleDrop, 150);
          return;
        }
        dropSub();
      };
      const scheduleDrop = () => { clearTimeout(closeTimer); closeTimer = setTimeout(settleDrop, 200); };
      const lifecycle = new AbortController();
      const finish = (id, restore = false) => {
        if (dismissMenu !== finish) return;
        dismissMenu = undefined;
        lifecycle.abort();
        dropSub();
        menu.remove();
        if (restore && previous?.isConnected) previous.focus({preventScroll:true});
        resolve(id);
      };
      dismissMenu = finish;
      const inside = node => node instanceof Node && (menu.contains(node) || submenu?.contains(node));
      document.addEventListener("pointerdown", event => {
        if (!inside(event.target)) finish(undefined, true);
      }, { capture: true, signal: lifecycle.signal });
      addEventListener("resize", () => finish(undefined, true), { signal: lifecycle.signal });
      addEventListener("scroll", event => {
        if (!inside(event.target)) finish(undefined, true);
      }, { capture: true, signal: lifecycle.signal });
      function fill(container, group) {
        const buttons = [];
        container.replaceChildren();
        for (const item of group) {
          if (item.type === "separator") {
            container.append(document.createElement("hr"));
            continue;
          }
          const button = document.createElement("button");
          button.type = "button";
          button.setAttribute("role", "menuitem");
          button.tabIndex = -1;
          button.textContent = item.label;
          if (item.submenu) button.setAttribute("aria-haspopup", "menu");
          owners.set(button, item);
          button.addEventListener("click", () => {
            if (item.submenu) openSub(item, button, true);
            else finish(item.id, true);
          });
          // 系统菜单（macOS / Windows）的子菜单都是悬停即展开，点一下才出是网页的坏习惯。
          button.addEventListener("pointerenter", event => {
            if (event.pointerType === "touch") return;
            clearTimeout(openTimer);
            clearTimeout(closeTimer);
            if (item.submenu) openTimer = setTimeout(() => openSub(item, button), 110);
            else if (submenu) scheduleDrop();
          });
          container.append(button);
          buttons.push(button);
        }
        return buttons;
      }
      function openSub(item, anchor, focusFirst) {
        if (!item.submenu?.length) return;
        if (submenuOwner === item && submenu) {
          if (focusFirst) submenu.querySelector("button")?.focus({preventScroll:true});
          return;
        }
        dropSub();
        const sub = document.createElement("div");
        sub.popover = "manual";
        sub.setAttribute("data-agy-file-submenu", "");
        sub.setAttribute("role", "menu");
        sub.setAttribute("aria-label", item.label);
        fill(sub, item.submenu);
        host.append(sub);
        sub.showPopover();
        const rect = anchor.getBoundingClientRect();
        const parent = (anchor.closest("[data-agy-file-menu]") || anchor).getBoundingClientRect();
        const width = sub.offsetWidth;
        const height = sub.offsetHeight;
        const left = parent.right + 2 + width > innerWidth - 4 ? parent.left - width - 2 : parent.right + 2;
        const top = rect.top - 4 + height > innerHeight - 4 ? innerHeight - height - 4 : rect.top - 4;
        sub.style.left = Math.max(4, left) + "px";
        sub.style.top = Math.max(4, top) + "px";
        submenu = sub;
        submenuOwner = item;
        sub.addEventListener("pointerenter", () => { clearTimeout(closeTimer); clearTimeout(openTimer); });
        sub.addEventListener("pointerleave", scheduleDrop);
        sub.addEventListener("keydown", event => {
          const buttons = [...sub.querySelectorAll("button")];
          const index = buttons.indexOf(document.activeElement);
          if (event.key === "Escape" || event.key === "ArrowLeft") {
            dropSub();
            anchor.focus({preventScroll:true});
          } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            buttons[(index + (event.key === "ArrowDown" ? 1 : -1) + buttons.length) % buttons.length]
              ?.focus({preventScroll:true});
          } else if (event.key === "Enter" || event.key === " ") {
            if (!event.repeat) buttons[index]?.click();
          } else return;
          event.preventDefault();
          event.stopPropagation();
        });
        if (focusFirst) sub.querySelector("button")?.focus({preventScroll:true});
      }
      const buttons = fill(menu, items);
      menu.addEventListener("pointerenter", () => { clearTimeout(closeTimer); });
      menu.addEventListener("pointerleave", () => { if (submenu) scheduleDrop(); });
      menu.addEventListener("keydown", event => {
        const list = [...menu.querySelectorAll("button")];
        const index = list.indexOf(document.activeElement);
        const current = owners.get(list[index]);
        if (event.key === "Escape") finish(undefined, true);
        else if (event.key === "Tab") { finish(undefined, true); return; }
        else if (event.key === "Enter" || event.key === " ") {
          if (!event.repeat) list[index]?.click();
        }
        else if (event.key === "ArrowRight" && current?.submenu) openSub(current, list[index], true);
        else if (event.key === "Home") list[0]?.focus({preventScroll:true});
        else if (event.key === "End") list.at(-1)?.focus({preventScroll:true});
        else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          list[(index + (event.key === "ArrowDown" ? 1 : -1) + list.length) % list.length]
            .focus({preventScroll:true});
        } else return;
        event.preventDefault();
        event.stopPropagation();
      });
      menu.addEventListener("toggle", event => { if (event.newState === "closed") finish(); });
      host.append(menu);
      menu.showPopover();
      // 尺寸要在 showPopover 之后才量得到；焦点也只有挂上 DOM 之后才给得进去。
      menu.style.left = Math.max(4, Math.min(x, innerWidth - menu.offsetWidth - 4)) + "px";
      menu.style.top = Math.max(4, Math.min(y, innerHeight - menu.offsetHeight - 4)) + "px";
      buttons[0]?.focus({preventScroll:true});
    });
  }

  async function openMenu(event) {
    dismissMenu?.();
    const id = ++menuId;
    if (!event.isTrusted || !(event.target instanceof Element)) return;
    const element = event.target.closest(`${linkSelector}, ${referenceSelector}`);
    if (!element || element.closest('[contenteditable="true"]')) return;
    const scope = element.closest(scopeSelector);
    const href = element.getAttribute("data-file-uri") || element.getAttribute("href") ||
      (scope && element.getAttribute("data-uri")) || "";
    const file = fileLink(href);
    if (file ? window.sshRemote?.kind === "ssh" : !scope || !/^https?:\/\//i.test(href) || !URL.canParse(href)) return;
    if (!file) {
      const url = new URL(href);
      if (url.origin === location.origin || url.username || url.password) return;
    }
    event.preventDefault();
    event.stopImmediatePropagation();
    const actions = new Map();
    const item = (name, label, select) => {
      actions.set(name, select);
      return {id: name, type: "normal", label};
    };
    const separator = name => ({id: name, type: "separator"});
    const preview = item("preview", "在 Antigravity 中打开", () => { if (element.isConnected) element.click(); });
    let items;
    try {
      if (file) {
        const info = await request("inspect", file);
        if (id !== menuId || !element.isConnected || events.signal.aborted) return;
        const openWith = [
          info.open && item("default", "默认应用", () => run("open", file)),
          info.choose && item("choose", "选择其他应用…", () => run("choose", file)),
        ].filter(Boolean);
        const path = info.path || file.path.replaceAll("/", "\\");
        items = [
          preview,
          openWith.length && {id: "open-with", type: "submenu", label: "打开方式", submenu: openWith},
          info.exists && typeof native.revealInFilePicker === "function" &&
            item("reveal", "在文件资源管理器中显示", () =>
              native.revealInFilePicker(new URL("file:///" + path.replaceAll("\\", "/").split("/")
                .map((part, i) => i ? encodeURIComponent(part) : part).join("/")).href)),
          info.github && typeof native.openExternal === "function" &&
            item("github", "在 GitHub 中打开", () => native.openExternal(info.github)),
          separator("file-actions"),
          info.save && item("save", "另存为…", () => run("save", file)),
          item("copy-path", "复制路径", () => copyText(path)),
          info.copy && item("copy-contents", "复制文件内容", () => run("copy", file)),
        ].filter(Boolean);
      } else {
        items = [
          preview,
          typeof native.openExternal === "function" &&
            item("external", "在外部浏览器中打开", () => native.openExternal(href)),
          separator("web-actions"),
          item("copy-link", "复制链接地址", () => copyText(href)),
        ].filter(Boolean);
      }
      const rect = element.getBoundingClientRect();
      const keyboard = event.clientX === 0 && event.clientY === 0;
      const selected = await chooseAction(items, element, keyboard ? rect.left : event.clientX,
        keyboard ? rect.bottom : event.clientY);
      if (!events.signal.aborted && id === menuId) await actions.get(selected)?.();
    } catch {
      if (!events.signal.aborted) showError("无法打开右键菜单或完成所选操作。");
    }
  }

  state.removeFileMenu = () => {
    events.abort();
    dismissMenu?.();
    if (pending) state.finishFileAction({id: pending.id, error: "文件操作已结束。"});
    clearTimeout(toastTimer);
    toast?.remove();
  };
  window.addEventListener("pointerdown", () => { if (!dismissMenu) menuId++; },
    {capture:true, signal:events.signal});
  window.addEventListener("contextmenu", openMenu, {capture: true, signal: events.signal});
})();
