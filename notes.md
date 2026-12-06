### v1.1.94

#### 修复
- 斜杠面板白屏：技能面板的中文描述不再改写 React 渲染的文本节点，改为写 `data-agy-zh` 属性、由 `theme.css` 的 `::after` 渲染。此前用 `textContent` 替换会让 React 记的节点引用失配，面板重新渲染（输入 `/` 后继续敲字、过滤、重开）即抛 `NotFoundError: removeChild`，整棵树被卸载成白屏。英文原文保留在 `data-agy-desc-en`。
- 注入握手版本 103 → 104，升级后 sidecar 自动重注入新脚本，无需改配置。

#### 产物
- 覆盖 `web/skill-i18n.js`、`web/theme.css`、`web/composer-status.js`、`composer_status.py`；README 补了「不要改回 textContent」的说明。

### v1.1.93

#### 界面（Apple HIG）
- `web/theme.css` 重建为 HIG 变量体系：13px/1.38 字阶、10px 卡片圆角、28px 控件、`light-dark()` 双主题、聚焦环与分割线统一走变量。
- `web/dashboard.css` 看板重排：26px 指标、紧凑表格（5px/10px 单元格）、吸顶半透明材质工具栏、26px 分段标签。
- `web/task-overview.css` 任务面板与任务库重排：修掉 `content-visibility` 把面板按 160px 估高导致的底部工具条被裁、进度条 5% 分段呈虚线、`summary` 原生三角改为 5px chevron。

#### 交互
- 样式热更新：注入前先移除旧的 `<style>`，改样式不必重启应用（握手版本 103）。

#### 新功能
- 技能面板中文描述：聊天输入框斜杠面板里，技能与 MCP 的说明显示为中文，悬停可看英文原文；只改显示层 DOM，不动 SKILL.md 与注册表。见 `web/skill-i18n.js`。

#### 产物
- `antigravity-usage-1.1.93-win-x64.zip` — 11,697,820 bytes，sha256 `057e1da84e088428d9d22d29c0e0802b86c3bdad8a8c06c5ba6d9047a4044478`
- `antigravity-usage-1.1.93-win-x64.zip.sha256` — 104 bytes
- `antigravity-usage-1.1.93-source-update.zip` — 164,103 bytes（覆盖安装包内 `web/`、`skills/` 与 Python 源码，适合已装旧版直接升级）

安装：解压 zip，双击 `Install.cmd`。