(() => {
  // 只改聊天输入框斜杠面板里“显示出来的”描述文字：技能/MCP 条目按名称查中文表，
  // 原文仍保留在 DOM（dataset.agyDescEn）并挂在悬停 title 上，文件与注册表一律不动。
  const state = window.__agyUsageStatus;
  if (!state || state.skillI18n === 104) return;
  state.skillI18n = 104;
  const ZH = {
    "btw": "不打断主对话，快速问一句。",
    "goal": "持续执行，直到指定目标完全达成。",
    "compact": "立即压缩对话（总结历史，释放上下文窗口）。",
    "schedule": "按周期或一次性定时执行指令。",
    "browser": "调用浏览器代理执行网页任务。",
    "plan": "先仔细规划，再执行任务。",
    "grill-me": "通过提问澄清需求，对齐方案。",
    "teamwork": "调用一组代理，自主推进大型项目。",
    "learn": "复盘近期的成功与纠正，沉淀可复用的技能或规则。",
    "boost": "调用 Boost 多代理编排器处理复杂任务。",
    "a11y-debugging": "用 Chrome DevTools MCP 按 web.dev 规范做无障碍调试与审计：语义 HTML、ARIA、焦点、键盘导航、点按区域与对比度。",
    "agy-customizations": "Antigravity 定制系统全解：定制项如何生效、加载优先级与发现机制，以及如何编写技能、规则、插件、钩子与 MCP 服务器。",
    "antigravity-guide": "Antigravity（AGY）完整指南与速查：CLI（agy）、2.0、IDE、Python SDK、斜杠命令、快捷键与定制项（技能、规则、MCP、sidecar）。",
    "automation": "交互式设计并创建定时后台自动化，适合「每天早晨汇总邮件」「每周一发待办」这类需求。",
    "chrome-devtools": "通过 MCP 使用 Chrome DevTools 调试、排障与浏览器自动化：查页面问题、驱动交互、分析性能、抓网络请求。",
    "chrome-devtools-cli": "用 shell 脚本或命令行走 CLI 使用 Chrome DevTools，自动化浏览器任务。",
    "chrome-extensions": "按 Manifest V3 最佳实践开发与发布 Chrome 扩展：创建、修改、调试，含权限说明、商店上架与审核申诉。",
    "cookie-debugging": "用 Chrome DevTools MCP 检查与调试 Cookie、会话状态、鉴权问题与 Cookie 同意合规（401/403、重定向、SameSite、第三方 Cookie）。",
    "debug-optimize-lcp": "用 Chrome DevTools MCP 调试并优化最大内容绘制（LCP）：页面加载慢、Core Web Vitals、首屏渲染提速。",
    "generative_ui": "在对话中直接渲染可交互的 HTML 组件：图表、数据可视化、控件与教学演示。",
    "mcp-app-development": "构建、打包与调试 MCP App：让 MCP 工具结果在对话、侧栏或整页中渲染成可交互界面。",
    "memory-leak-debugging": "诊断并修复 JavaScript / Node.js 内存泄漏：高内存占用、OOM、堆快照对比与检查。",
    "migrate-agent-settings": "迁移用户的 MCP 服务器、技能、斜杠命令、子代理与安装配置。",
    "migrate-workflows": "把旧的 workflow 自动迁移为现代技能，覆盖全局与项目范围。",
    "modern-web-guidance": "现代 Web 开发最佳实践检索：HTML/CSS 与客户端 JS 的新 API、组件、性能与可访问性，避免过时写法。",
    "playwright-cli": "用 Playwright 自动化浏览器交互、测试页面与编写测试。",
    "plugin": "如何管理并创建插件：带命名空间的技能、代理等打包集合。",
    "provincial-hydro-forecasting": "省级水电出力预测方法论：实证诊断、官方数据交叉校验、数据延迟审计、物理规律发现与滚动建模（D1–D7 与月尺度）。",
    "reverse-engineer-anything": "逆向原生、托管、Electron/JS、打包产物、固件与浏览器目标；也可从实例或抓包构建 Web 应用的 AgentEnv。",
    "review-candidate": "对「电力现货电价外推预测算法」面试题的候选人代码与报告做自动化审查与评分（题目 4.0）。",
    "run-workflow": "如何用 run_workflow 编写并运行动态 workflow 脚本。",
    "smooth-forecast-calibrate": "96 点（15 分钟）历史预测曲线平滑校准与 MySQL 回写：把偏差收敛到目标区间。",
    "swarm": "（预览 · 耗额度）运行 swarm：多个代理并行协作。",
    "troubleshooting": "用 Chrome DevTools MCP 与文档排查连接与运行问题。",
    "ui-ux-pro-max": "UI/UX 设计智能：50 种风格、21 套配色、50 组字体搭配、20 类图表、9 种技术栈。",
    "usage-dashboard": "打开 Antigravity 本机用量看板：Token、缓存、生成速度、上下文、额度与历史 API 参考费用。",
  };
  const schedule = window.requestAnimationFrame || (fn => setTimeout(fn, 16));
  let queued = 0;
  function translate(option) {
    const inner = option.firstElementChild;
    if (!inner) return;
    const spans = [];
    for (const child of inner.children) if (child.tagName === "SPAN") spans.push(child);
    const desc = spans[2];
    if (!desc) return;
    const name = spans[1] && spans[1].textContent.trim();
    const text = name && ZH[name];
    if (!text) return;
    // 只写属性，绝不改写 React 管的文本节点。直接改 textContent 会打乱 React 记的
    // 文本节点引用，面板一刷新就抛 NotFoundError: removeChild，整棵树被卸掉 → 白屏。
    option.dataset.agyI18n = name;
    if (desc.getAttribute("data-agy-zh") === text) return;
    desc.setAttribute("data-agy-desc-en", desc.textContent.trim());
    desc.setAttribute("data-agy-zh", text);
  }
  function sweep() {
    queued = 0;
    for (const list of document.querySelectorAll('[role="listbox"]')) {
      for (const option of list.querySelectorAll('[role="option"]')) translate(option);
    }
  }
  function queue() { if (!queued) queued = schedule(sweep); }
  new MutationObserver(queue).observe(document.documentElement, { childList: true, subtree: true });
  document.addEventListener("input", queue, true);
  document.addEventListener("focusin", queue, true);
  queue();
})();
