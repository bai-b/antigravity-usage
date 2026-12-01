(() => {
const VERSION = 53;
function createDashboard(root, load, initialConversation) {
const $ = id => root.querySelector("#" + id);
const NS = "http://www.w3.org/2000/svg";
const whole = new Intl.NumberFormat("zh-CN");
const precise = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 2, minimumFractionDigits: 2});
const smallMoney = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 6, minimumFractionDigits: 2});
const compact = new Intl.NumberFormat("en", {notation: "compact", maximumFractionDigits: 1});
const localDate = new Intl.DateTimeFormat("sv-SE", {timeZone: "Asia/Shanghai"});
const localTime = new Intl.DateTimeFormat("sv-SE", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit"
});
const num = v => v == null ? "—" : whole.format(v);
const money = (v, mark) => v == null ? "—" : mark + precise.format(v);
const pct = v => v == null ? "—" : precise.format(v * 100) + "%";
const speed = v => v == null ? "—" : precise.format(v) + " tok/s";
const stamp = v => v && !Number.isNaN(Date.parse(v)) ? localTime.format(new Date(v)) : "—";
const usd = v => money(v, "$");
const cny = v => money(v, "¥");
const ratio = (a, b) => a != null && b ? a / b : null;
const short = v => v == null ? "—" : v >= 1e8 ? precise.format(v / 1e8) + " 亿" : v >= 1e4 ? precise.format(v / 1e4) + " 万" : num(v);
let wanted = initialConversation || "";
let follow = !wanted;
let loading = false;
let pending = false;
let disposed = false;
let metric = "total";
let chartMode = "heat";
let view = "daily";
let lastReport = null;
let windowHours = 0;
let windowDay = false;
let healthWindow = "24h";
let cycleActive = false;
let requestPage = 0;
const heatmaps = Object.fromEntries(["health", "usage-heat"].map(prefix =>
  [prefix, {page: 0, selected: new Set(), signature: "", choices: ""}]));
const healthName = label => label || "未归属错误";

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function shape(tag, attrs) {
  const node = document.createElementNS(NS, tag);
  for (const key in attrs) node.setAttribute(key, attrs[key]);
  return node;
}

function tiles(items, trend) {
  $("tiles").replaceChildren(...items.map(([name, value, note, metricKey]) => {
    const cell = element("div", null, "metric");
    cell.append(element("p", name, "label"), element("p", value, "value"), element("p", note, "note"));
    const data = trend.slice(-32).map(row => row[metricKey] ?? 0);
    if (data.length > 1) {
      const max = Math.max(...data) || 1;
      const points = data.map((v, i) => `${i * 180 / (data.length - 1)},${25 - v / max * 22}`).join(" ");
      const svg = shape("svg", {viewBox:"0 0 180 27", preserveAspectRatio:"none", "aria-hidden":true});
      svg.append(shape("polygon", {points:`0,27 ${points} 180,27`, fill:"currentColor", opacity:.10}),
        shape("polyline", {points, fill:"none", stroke:"currentColor", "stroke-width":2, "vector-effect":"non-scaling-stroke"}));
      cell.append(svg);
    }
    return cell;
  }));
}

function table(headers, rows, empty) {
  const head = element("thead");
  const headRow = element("tr");
  headRow.append(...headers.map(name => element("th", name)));
  head.append(headRow);
  const body = element("tbody");
  if (!rows.length) {
    const row = element("tr");
    const cell = element("td", empty, "empty");
    cell.colSpan = headers.length;
    row.append(cell);
    body.append(row);
  } else {
    for (const values of rows) {
      const row = element("tr");
      row.append(...values.map(value => {
        const cell = element("td");
        cell.append(value);
        return cell;
      }));
      body.append(row);
    }
  }
  const node = element("table");
  node.append(head, body);
  return node;
}

function setOptions(select, entries) {
  const options = select.options;
  if (options.length === entries.length && entries.every(([label, value], i) =>
    options[i].value === value && options[i].text === label)) return;
  select.replaceChildren(...entries.map(([label, value]) => new Option(label, value)));
}

function drawHeatPicker(prefix, models, state) {
  const {selected} = state;
  const labels = [...new Set([...models.map(row => row.label), ...selected])];
  const trigger = $(prefix + "-picker-caption");
  const picker = $(prefix + "-picker");
  trigger.disabled = !labels.length;
  if (!labels.length && picker.matches(":popover-open")) picker.hidePopover();
  trigger.textContent = !selected.size ? "全部模型"
    : selected.size === 1 ? healthName(selected.values().next().value)
      : "已选 " + num(selected.size) + " 项";
  const choices = $(prefix + "-options");
  const key = JSON.stringify(labels);
  if (key !== state.choices) {
    state.choices = key;
    const focused = root.activeElement || document.activeElement;
    const options = labels.map(value => {
      const label = element("label");
      const input = element("input");
      input.type = "checkbox";
      input.value = value;
      label.append(input, element("span", healthName(value)));
      return label;
    });
    const wasFocused = choices.contains(focused);
    choices.replaceChildren(...options);
    if (wasFocused) {
      const target = options.find(label => label.firstChild.value === focused.value)?.firstChild;
      (target || trigger).focus({preventScroll: true});
    }
  }
  for (const input of choices.querySelectorAll("input")) {
    input.checked = selected.has(input.value);
  }
}

function heatMoney(amount, mark = "$") {
  if (amount == null) return "—";
  if (amount > 0 && amount < 0.000001) return "< " + mark + "0.000001";
  return mark + (amount < 0.01 ? smallMoney : precise).format(amount);
}

function heatDetail(heatMetric, column, row, point) {
  if (heatMetric === "health") {
    if (!row.label) return column + " · " + num(point.errors) + " 条会话错误，缺少对应模型记录";
    const timing = point.median_ttft == null ? "暂无首 Token 耗时"
      : "首 Token 中位数 " + precise.format(point.median_ttft) + " 秒（" + num(point.timed) + " 条）";
    return column + " · " + (point.errors ? "有异常" : "无异常") + " · 完成 " + num(point.done)
      + " · 异常 " + num(point.errors)
      + (point.target_only ? "（其中 " + num(point.target_only) + " 条仅确认请求目标）" : "") + " · " + timing;
  }
  if (heatMetric !== "usd") {
    return column + " · " + num(point[heatMetric]) + (heatMetric === "total" ? " Token" : " 次请求");
  }
  const cost = point.usd == null ? "暂无可计价记录" : "API 参考价 " + heatMoney(point.usd)
    + (point.cny == null ? "" : "（" + heatMoney(point.cny, "¥") + "）");
  return column + " · " + cost + (point.unpriced ? " · " + num(point.unpriced) + " 次未计价" : "");
}

let tipNode;
function showHeatTip(text, x, y) {
  if (disposed) return;
  if (!tipNode || !tipNode.isConnected) {
    tipNode = element("p", null, "heat-tip");
    tipNode.hidden = true;
    tipNode.setAttribute("role", "tooltip");
    (root.body || root).append(tipNode);
  }
  if (tipNode.textContent !== text) tipNode.textContent = text;
  tipNode.hidden = false;
  const bounds = tipNode.getBoundingClientRect();
  tipNode.style.left = Math.min(Math.max(8, x + 14), Math.max(8, innerWidth - bounds.width - 8)) + "px";
  tipNode.style.top = (y - bounds.height - 12 < 8 ? y + 18 : y - bounds.height - 12) + "px";
}
function hideHeatTip() {
  if (tipNode) tipNode.hidden = true;
}
function attachHeatTip(host, text) {
  host.addEventListener("pointerenter", event => showHeatTip(text, event.clientX, event.clientY));
  host.addEventListener("pointermove", event => showHeatTip(text, event.clientX, event.clientY));
  host.addEventListener("pointerleave", hideHeatTip);
  host.addEventListener("pointerdown", event => showHeatTip(text, event.clientX, event.clientY));
  host.addEventListener("focus", () => {
    const box = host.getBoundingClientRect();
    showHeatTip(text, box.left + box.width / 2, box.top);
  });
  host.addEventListener("blur", hideHeatTip);
}

function drawHeatmap(prefix) {
  const grid = $(prefix + "-grid");
  const health = prefix === "health";
  const heatMetric = health ? "health" : metric;
  const state = heatmaps[prefix];
  const data = health ? lastReport?.health : lastReport?.usage_heatmap;
  let buckets = data?.buckets || [];
  const models = data?.models || [];
  const hourly = data?.window === "24h" || data?.granularity === "hour";
  if (!health && !hourly && buckets.length && buckets.length < 365 && !cycleActive && !$("start").value && !$("end").value) {
    const last = Date.parse(localDate.format(new Date()) + "T00:00:00Z");
    const first = Date.parse(buckets[0] + "T00:00:00Z");
    const day = 86400000;
    const count = Math.ceil((last - first) / day) + 1;
    if (count > 0 && count <= 365) {
      buckets = Array.from({length:365}, (_, i) => new Date(last - (364 - i) * day).toISOString().slice(0, 10));
    }
  }
  const size = health ? 56 : hourly ? 48 : 365;
  const pages = Math.max(1, Math.ceil(buckets.length / size));
  state.page = Math.min(state.page, pages - 1);
  const to = buckets.length - state.page * size;
  const columns = buckets.slice(Math.max(0, to - size), to);
  const key = JSON.stringify([heatMetric, columns[0], columns.at(-1), state.page, [...state.selected], data]);
  $(health ? "health-caption" : "chart-caption").textContent = columns.length
    ? columns[0] + " 至 " + columns.at(-1) + " · 每格一" + (hourly ? "小时" : "天") + " · 北京时间"
    : "北京时间";
  if (key === state.signature) return;
  state.signature = key;
  drawHeatPicker(prefix, models, state);
  if (!health) $("usage-heat-unpriced").hidden = metric !== "usd";
  const visible = state.selected.size ? models.filter(row => state.selected.has(row.label)) : models;
  if (!visible.length || !columns.length) {
    grid.replaceChildren(element("p", "当前筛选暂无模型记录", "empty"));
    return;
  }
  const focused = root.activeElement || document.activeElement;
  const active = grid.contains(focused) ? focused.dataset?.healthCell : null;
  let nextFocus;
  function makeCell(column, row, maximum) {
    const point = row.cells[column];
    if (!point) {
      const empty = element("span", null, "health-cell health-empty");
      attachHeatTip(empty, column + " · 无记录");
      return empty;
    }
    const amount = point[heatMetric];
    const tone = health ? (point.errors ? "health-error" : "health-done") : amount == null ? "heat-unpriced" : "heat-usage";
    const button = element("button", null, "health-cell " + tone);
    if (tone === "heat-usage") button.dataset.level = Math.max(1, Math.ceil(5 * Math.sqrt(amount / (maximum || 1))));
    const detail = heatDetail(heatMetric, column, row, point);
    const name = health ? healthName(row.label) : "用量";
    button.type = "button";
    button.dataset.healthCell = name + "|" + column;
    button.setAttribute("aria-label", name + " · " + detail);
    attachHeatTip(button, detail);
    if (button.dataset.healthCell === active) nextFocus = button;
    return button;
  }
  function axis() {
    const line = element("div", null, "heat-axis");
    const ticks = Math.min(5, columns.length);
    for (let i = 0; i < ticks; i++) {
      const day = columns[Math.round(i * (columns.length - 1) / Math.max(1, ticks - 1))];
      line.append(element("span", hourly ? day.slice(11) : day.slice(5).replace("-", "/")));
    }
    return line;
  }
  const body = element("div", null, "heat-scroll");
  if (health) {
    const timeline = element("div", null, "health-timeline");
    timeline.style.setProperty("--heat-columns", columns.length);
    for (const row of visible) {
      const title = element("span", healthName(row.label), "health-model");
      title.title = title.textContent;
      const cells = element("div", null, "health-cells");
      cells.append(...columns.map(column => makeCell(column, row)));
      const points = columns.map(column => row.cells[column]).filter(Boolean);
      const ok = points.reduce((sum, point) => sum + point.done, 0);
      const faults = points.reduce((sum, point) => sum + point.errors, 0);
      timeline.append(title, cells, element("span", ok + faults ? Math.round(100 * ok / (ok + faults)) + "%" : "—", "health-rate"));
    }
    timeline.append(element("span"), axis(), element("span"));
    body.append(timeline);
  } else {
    const totals = {cells: Object.create(null)};
    let maximum = 0;
    for (const column of columns) {
      const points = visible.map(row => row.cells[column]).filter(Boolean);
      if (!points.length) continue;
      const combined = Object.fromEntries(["calls", "total", "unpriced"].map(name =>
        [name, points.reduce((sum, point) => sum + (point[name] || 0), 0)]));
      for (const name of ["usd", "cny"]) {
        const priced = points.filter(point => point[name] != null);
        combined[name] = priced.length ? priced.reduce((sum, point) => sum + point[name], 0) : null;
      }
      totals.cells[column] = combined;
      maximum = Math.max(maximum, combined[heatMetric] || 0);
    }
    const strip = hourly || columns.length <= 31;
    const lead = strip ? 0 : (new Date(columns[0] + "T12:00:00Z").getUTCDay() + 6) % 7;
    const weekCount = strip ? columns.length : Math.ceil((columns.length + lead) / 7);
    const calendar = element("div", null, "heat-calendar" + (strip ? " hourly" : ""));
    calendar.style.setProperty("--heat-columns", weekCount);
    calendar.append(...Array.from({length: lead}, () => element("span", null, "health-cell")),
      ...columns.map(column => makeCell(column, totals, maximum)));
    const frame = element("div", null, "heat-calendar-frame");
    frame.style.setProperty("--heat-columns", weekCount);
    frame.append(calendar, axis());
    body.append(frame);
  }
  grid.replaceChildren(body);
  if (pages > 1) {
    const paging = element("div", null, "heat-paging");
    for (const [name, diff] of [["更早", 1], ["更新", -1]]) {
      const button = element("button", name, "ghost");
      button.type = "button";
      button.disabled = state.page + diff < 0 || state.page + diff >= pages;
      button.addEventListener("click", () => { state.page += diff; drawHeatmap(prefix); });
      paging.append(button);
    }
    grid.append(paging);
  }
  nextFocus?.focus({preventScroll: true});
}

function pick(day) {
  return metric === "usd" ? (day.usd || 0) : metric === "calls" ? day.calls : day.total;
}

function label(value) {
  return metric === "usd" ? usd(value) : metric === "calls" ? num(value) + " 次" : num(value) + " Token";
}

function detail(day) {
  return day.day.slice(5) + " · " + label(pick(day)) + " · " + num(day.calls) + " 次 · " + cny(day.cny);
}

function axisText(value) {
  if (metric === "usd") return "$" + (value >= 1000 ? precise.format(value / 1000) + "k" : compact.format(value));
  if (metric === "calls") return value >= 1000 ? precise.format(value / 1000) + "k" : whole.format(Math.round(value));
  return value >= 1e8 ? precise.format(value / 1e8) + "亿" : value >= 1e4 ? Math.round(value / 1e4) + "万" : whole.format(Math.round(value));
}

function seriesOf(report) {
  return report.granularity === "hour" && report.hourly ? report.hourly : report.days;
}

function drawUsageChart() {
  const heat = chartMode === "heat";
  if (!heat && $("usage-heat-picker").matches(":popover-open")) $("usage-heat-picker").hidePopover();
  $("bar-chart").hidden = heat;
  $("usage-heat-chart").hidden = !heat;
  if (!lastReport) return;
  const name = {usd: "费用", total: "Token 用量", calls: "请求数"}[metric];
  $("chart-title").textContent = heat ? "用量热力图" : name + " · 按" + (lastReport.granularity === "hour" ? "小时" : "天");
  if (heat) drawHeatmap("usage-heat");
  else chart(seriesOf(lastReport));
}

function chart(days) {
  const svg = $("chart-svg");
  const caption = $("chart-caption");
  const axis = $("yaxis");
  const ticks = $("xaxis");
  if (!days.length) {
    svg.replaceChildren();
    axis.replaceChildren();
    ticks.replaceChildren();
    caption.textContent = "当前日期范围没有用量";
    return;
  }
  const W = 1000;
  const H = 240;
  const top = 10;
  const values = days.map(pick);
  const max = Math.max(...values, 1);
  const slot = W / days.length;
  const width = Math.max(3, Math.min(56, slot * 0.62));
  const gridGroup = shape("g", {class: "grid"});
  for (let step = 0; step <= 3; step++) {
    const gy = top + (H - top) * step / 3;
    gridGroup.append(shape("line", {x1: 0, x2: W, y1: gy, y2: gy, "vector-effect": "non-scaling-stroke"}));
  }
  const group = shape("g", {class: "bars"});
  const bars = days.map((day, index) => {
    const share = Math.max(0, Math.min(1, pick(day) / max));
    const height = share > 0 ? Math.max(1.5, (H - top) * share) : 0;
    const bar = shape("rect", {
      x: (slot * index + (slot - width) / 2).toFixed(1),
      y: (H - height).toFixed(1),
      width: width.toFixed(1),
      height: height.toFixed(1),
      rx: 2,
      class: "bar"
    });
    group.append(bar);
    return bar;
  });
  svg.replaceChildren(gridGroup, group);
  axis.replaceChildren(...[0, 1, 2, 3].map(step => element("span", axisText(max * (3 - step) / 3))));
  const step = Math.max(1, Math.ceil(days.length / 8));
  const last = days.length - 1;
  const marks = [];
  for (let index = 0; index <= last; index += step) marks.push(index);
  if (marks[marks.length - 1] !== last) {
    if (last - marks[marks.length - 1] < Math.max(1, step / 2)) marks.pop();
    marks.push(last);
  }
  const marked = new Set(marks);
  ticks.replaceChildren(...days.map((day, index) =>
    element("span", marked.has(index) ? (day.hour || day.day.slice(5)) : "")));
  let active = -1;
  const mark = index => {
    if (active === index) return;
    if (active >= 0 && bars[active]) bars[active].classList.remove("hot");
    active = index;
    if (index >= 0 && bars[index]) bars[index].classList.add("hot");
  };
  const plot = $("plot");
  plot.onpointermove = event => {
    const box = event.currentTarget.getBoundingClientRect();
    if (!box.width) return;
    const position = Math.min(0.9999, Math.max(0, (event.clientX - box.left) / box.width));
    const index = Math.floor(position * days.length);
    mark(index);
    caption.textContent = detail(days[index]);
  };
  plot.onpointerleave = () => {
    mark(-1);
    caption.textContent = detail(days[days.length - 1]);
  };
  mark(-1);
  caption.textContent = detail(days[days.length - 1]);
}

function shares(models) {
  const ordered = models.toSorted((a, b) => b.total - a.total);
  const rows = ordered.slice(0, 6);
  const note = $("share-note");
  if (!rows.length) {
    $("shares").replaceChildren(element("p", "当前筛选没有模型记录", "empty"));
    note.textContent = "";
    return;
  }
  const sum = (items, field) => items.reduce((total, item) => total + (item[field] ?? 0), 0);
  const rest = ordered.slice(6);
  if (rest.length) rows.push({model:"其他模型", total:sum(rest, "total"), usd:rest.some(row => row.usd != null) ? sum(rest, "usd") : null});
  const colors = ["#5796e6", "#e9af35", "#4bb898", "#a78be3", "#df7c7c", "#6bb9c7", "#a0a0a0"];
  const area = element("div", null, "share-rings");
  for (const [field, label, format] of [["total", "Token", short], ["usd", "参考费用", usd]]) {
    const total = sum(rows, field);
    const ring = element("div", null, "share-ring");
    ring.setAttribute("role", "img");
    ring.setAttribute("aria-label", label + "分布 · " + format(total || null));
    let angle = 0;
    const bands = [];
    rows.forEach((row, index) => {
      if (!row[field] || !total) return;
      const next = angle + row[field] / total * 100;
      bands.push(`${colors[index]} ${angle}% ${next}%`);
      angle = next;
    });
    if (bands.length) ring.style.background = "conic-gradient(" + bands.join(", ") + ")";
    const center = element("div", null, "share-ring-center");
    center.append(element("strong", format(total || null)), element("span", label));
    ring.append(center);
    area.append(ring);
  }
  const legend = table(["模型", "Token", "参考费用"], rows.map((item, index) => {
    const name = element("span", null, "distribution-name");
    const dot = element("i");
    dot.style.backgroundColor = colors[index];
    dot.setAttribute("aria-hidden", "true");
    name.append(dot, document.createTextNode(item.model));
    return [name, short(item.total), usd(item.usd)];
  }), "暂无数据");
  note.textContent = "";
  $("shares").replaceChildren(area, legend);
}

function modelName(model) {
  const name = element("span", model.model);
  if (model.ids?.length) name.title = model.ids.join(" · ");
  return name;
}

function renderQuota(report, area, note) {
  const quota = report.quota;
  note.textContent = quota?.available ? (quota.read_at ? "同步于 " + stamp(quota.read_at) : "") : "暂未读到宿主额度";
  const groups = quota?.groups || [];
  if (!groups.length) {
    area.replaceChildren(element("p", "暂无模型组额度", "empty"));
    return;
  }
  const cards = element("div", null, "quota-cards");
  for (const group of groups) {
    const card = element("article", null, "quota-card");
    const name = element("h3", group.name || "模型额度");
    name.title = group.models.join("、");
    const windows = element("div", null, "quota-windows");
    for (const item of group.buckets || []) {
      const period = item.window === "5h" ? "5 小时限额" : "周限额";
      const slice = element("div", null, "quota-window");
      const head = element("div", null, "quota-window-head");
      const fraction = item.remaining;
      head.append(element("h4", period), element("strong", pct(fraction)));
      const meter = element("progress");
      meter.max = 1;
      meter.value = fraction ?? 0;
      meter.setAttribute("aria-label", `${group.name} ${period}剩余比例`);
      if (fraction == null) meter.hidden = true;
      const meta = element("div", null, "quota-window-meta");
      meta.append(element("span", fraction == null ? "已用 —" : `已用 ${pct(1 - fraction)}`),
        element("time", item.reset ? `重置 ${stamp(item.reset).slice(5, 16)}` : "暂无重置时间"));
      const details = report.quota_detail?.[group.name]?.[item.window];
      const footer = element("div", null, "quota-window-footer");
      const viewCycle = element("button", "查看本机用量", "table-action");
      viewCycle.type = "button";
      viewCycle.disabled = !item.reset || Date.parse(item.reset) <= Date.now();
      viewCycle.hidden = viewCycle.disabled;
      viewCycle.addEventListener("click", () => {
        $("quota-group").value = group.name;
        $("cycle").value = item.window;
        $("date-range").value = "cycle";
        setView("daily");
        chooseRange();
      });
      const estimate = details?.calibration;
      footer.append(element("span", estimate?.equivalent_remaining_tokens == null
        ? details ? `本机 ${short(details.total)} Token · ${usd(details.usd)}` : "" :
          `剩余估算 ${short(estimate.equivalent_remaining_tokens)} Token · ${usd(estimate.equivalent_remaining_usd)}`), viewCycle);
      slice.append(head, meter, meta, footer);
      windows.append(slice);
    }
    card.append(name, windows);
    cards.append(card);
  }
  area.replaceChildren(cards);
}

function drawComparison(report) {
  const task = $("gemini-task").value;
  const rank = item => item.composite ? "high" : ({low:"low", minimal:"low", medium:"medium",
    high:"high", xhigh:"high"})[item.effort];
  const example = rates => rates?.input != null && rates?.output != null ? rates.input * .01 + rates.output * .001 : null;
  const charge = value => value == null ? "待核实" : "$" + smallMoney.format(value);
  const compare = item => item.composite ? null : example(item.phases[0]?.rates);
  const options = (report.gemini_comparison || []).filter(item => task === "all" || rank(item) === task);
  options.sort((a, b) => (compare(a) ?? Infinity) - (compare(b) ?? Infinity));
  const entries = options.map(item => {
    const phaseCell = field => {
      const cell = element("div");
      if (!item.phases.length) return "待核实";
      for (const [i, phase] of item.phases.entries()) {
        const line = element("div", (item.composite ? (i ? "执行 " : "规划 ") : "") + charge(phase.rates?.[field]));
        line.title = phase.model || "未确认 API 型号";
        cell.append(line);
      }
      return cell;
    };
    const perf = element("span", speed(item.speed));
    perf.title = item.timed + " 次有速率记录的调用";
    const latency = element("span", item.ttft == null ? "—" : precise.format(item.ttft) + " 秒");
    latency.title = item.ttft_n + " 次有首 Token 延时记录的调用";
    return [item.label, phaseCell("input"), phaseCell("output"), item.composite ? "按阶段用量" : charge(compare(item)),
      perf, latency, num(item.calls), num(item.limit)];
  });
  $("gemini-basis").textContent = "按思考档位筛选，单模型按示例费用从低到高排列。示例按 1 万输入、1 千输出 Token、无缓存计算。";
  $("gemini-table").replaceChildren(table(["模型 / 思考档位", "输入 $/百万", "输出 $/百万", "示例费用",
    "本机输出速率", "首 Token 中位数", "本机调用", "上下文上限"], entries,
    report.gemini_comparison == null ? "正在读取模型对比…" : options.length ? "" :
      (task === "all" ? "当前未读到可选 Gemini 模型" : "当前没有匹配此档位的模型，可切换到全部档位")));
  const sources = report.price_sources || {};
  const asOf = source => (source?.checked || source?.bundled || "未知") + (source?.failed ? "（更新待重试）" : "");
  $("gemini-source").textContent = "Google Cloud 标准 API 参考价 · " + asOf(sources.google)
    + "。规划 / 执行映射 · " + asOf(sources.routes)
    + "。速率与延时来自筛选范围内同一型号的调用。任务难度按思考档位建议，质量需结合实际任务判断。";
}

function renderTable(report, rows) {
  rows = rows || seriesOf(report);
  const area = $(view === "daily" ? "daily-area" : "table-area");
  const note = $(view === "daily" ? "daily-note" : "view-note");
  $("detail-panel").classList.toggle("quota-panel", view === "quota");
  $("project-sort-field").hidden = view !== "projects";
  $("request-filters").hidden = view !== "recent";
  $("gemini-compare").hidden = view !== "models";
  if (view === "projects") {
    note.textContent = "点击项目查看其用量与会话。";
    const projects = report.projects.filter(item => item.calls);
    const sort = $("project-sort").value;
    const amounts = projects.toSorted((a, b) => (b[sort] ?? -1) - (a[sort] ?? -1));
    area.replaceChildren(table(["项目", "请求", "Token", "参考费用", "缓存命中率"], amounts.map(item => {
      const button = element("button", item.name, "table-action");
      button.type = "button";
      button.addEventListener("click", () => {
        $("project").value = item.id;
        setView("sessions");
        selectProject();
      });
      return [button, num(item.calls), num(item.total), usd(item.usd), pct(item.hit)];
    }), "当前筛选没有项目用量"));
    return;
  }
  if (view === "models") {
    drawComparison(report);
    note.textContent = "规划和执行按各自的模型计价。无法确认模型或找不到公开价格的记录只计 Token。";
    area.replaceChildren(table(
      ["模型", "API 计价模型", "调用", "Token", "已计价 Token", "参考费用", "平均每次", "未计价"],
      report.models.map(model => [
        modelName(model), model.billing_models?.join(" · ") || "—",
        num(model.calls), num(model.total), num(model.priced_tokens), usd(model.usd),
        model.priced ? usd(model.usd / model.priced) : "—",
        model.unpriced ? element("span", num(model.unpriced), "tag warn") : "0"
      ]), "当前筛选没有数据"));
    return;
  }
  if (view === "recent") {
    note.textContent = "同会话、实际模型和阶段的短间隔缓存骤降标为疑似异常，已排除记录中的上下文压缩。";
    const query = report.requests;
    if (!query) {
      area.replaceChildren(element("p", "正在读取调用明细…", "empty"));
      return;
    }
    const model = $("request-model");
    const selected = model.value;
    setOptions(model, [["全部模型", ""], ...[...new Set([...report.models.map(x => x.model),
      ...report.health.models.map(x => x.label).filter(Boolean), selected].filter(Boolean))].map(name => [name, name])]);
    model.value = selected;
    const pages = Math.max(1, Math.ceil(query.total / query.page_size));
    requestPage = query.page;
    $("request-page").textContent = `${query.page + 1} / ${pages} 页 · ${num(query.total)} 条`;
    $("request-back").disabled = query.page === 0;
    $("request-next").disabled = query.page + 1 >= pages;
    area.replaceChildren(table(
      ["时间", "会话", "模型", "API 计价模型", "阶段", "状态", "未缓存输入", "缓存读取", "缓存写入", "输出", "首 Token", "速率", "参考费用"],
      query.rows.map(row => {
        const model = element("span", row.label);
        if (row.recorded_model) model.title = row.recorded_model;
        if (row.source) model.append(element("small", row.source, "error-source"));
        return [stamp(row.time), row.session_title, model, row.billing_model || "—",
        {planning:"规划", implementing:"执行", compaction:"上下文压缩", checkpoint:"检查点"}[row.phase] || "—",
        row.status === "success" ? "完成" : element("span", row.status === "cache" ? "疑似掉缓存" : row.reason || "调用异常", "tag warn"),
        num(row.uncached), num(row.cached), num(row.written), num(row.output), row.ttft == null ? "—" : precise.format(row.ttft) + " 秒",
        speed(ratio(row.output, row.seconds)), usd(row.usd)];
      }), "暂无符合条件的调用"));
    return;
  }
  if (view === "sessions") {
    note.textContent = "压缩 = 该会话发生过的上下文压缩（checkpoint）次数。";
    area.replaceChildren(table(
      ["会话", "调用", "Token", "压缩", "参考费用", "人民币"],
      report.sessions.filter(item => !report.project || item.project === report.project).map(item => [
        item.title, num(item.calls), num(item.total), num(item.compactions ?? 0), usd(item.usd), cny(item.cny)
      ]), "还没有读到会话记录"));
    return;
  }
  if (view === "quota") {
    renderQuota(report, area, note);
    return;
  }
  note.textContent = windowDay
    ? "当天按小时聚合，最新一小时在最上方。"
    : windowHours
    ? "按小时聚合，最新一小时在最上方。"
    : "汇率按用量发生日期取历史值，接口不可用时用兜底汇率。";
  area.replaceChildren(table(
    [windowHours ? "时刻" : "日期", "Token", "命中率", "参考费用", "人民币", "汇率"],
    [...rows].reverse().map(day => [
      day.day, num(day.total), pct(day.hit), usd(day.usd), cny(day.cny),
      day.fx_rate == null ? "—" : String(day.fx_rate)
    ]), "当前筛选没有数据"));
}

let sessionSignature = "";
function drawSessions(report) {
  const query = $("session-search").value.trim().toLocaleLowerCase();
  const list = $("session");
  const selected = follow ? "" : wanted;
  const choices = [["", "跟随最近活跃会话"], ...report.sessions
    .filter(item => !report.project || item.project === report.project).map(item => [item.id, item.title])];
  if (selected && !choices.some(([id]) => id === selected)) choices.push([selected, "该会话暂无用量记录"]);
  const visible = choices.filter(([, title]) => title.toLocaleLowerCase().includes(query));
  const signature = JSON.stringify([selected, visible]);
  if (signature === sessionSignature) return;
  sessionSignature = signature;
  const active = root.activeElement || document.activeElement;
  const focused = list.contains(active) ? active.value : null;
  const scroll = list.scrollTop;
  list.replaceChildren(...visible.map(([id, title]) => {
    const row = element("label", null, "session-row");
    const input = element("input");
    input.type = "radio";
    input.name = "usage-session";
    input.value = id;
    input.checked = id === selected;
    row.append(input, element("span", title));
    return row;
  }));
  if (!visible.length) list.append(element("p", "没有匹配的会话", "empty"));
  if (focused != null) ([...list.querySelectorAll("input")].find(node => node.value === focused)
    || $("session-search")).focus({preventScroll:true});
  list.scrollTop = scroll;
}

function draw(report) {
  const project = $("project");
  const group = $("quota-group");
  const groupName = group.value;
  setOptions(project, [["全部项目", ""], ...report.projects.map(item => [item.name, item.id])]);
  project.value = report.project;
  setOptions(group, (report.quota?.groups || []).map(item => [item.name, item.name]));
  if ([...group.options].some(item => item.value === groupName)) group.value = groupName;
  $("quota-period").disabled = !group.options.length;
  const period = report.period;
  $("quota-period-note").textContent = period ? `本机统计起点 ${stamp(period.start).slice(5, 16)}（${period.boundary === "observed-reset" ? "已观测重置" : "按重置时间回推"}）` : "";
  const calibration = period?.calibration;
  $("quota-sample-note").textContent = !period ? "" :
    (calibration?.equivalent_remaining_tokens != null
      ? `同类调用估算剩余 ${short(calibration.equivalent_remaining_tokens)} Token`
      : "") +
    (calibration?.unmatched > 0 ? ` · ${pct(calibration.unmatched)} 额度下降暂无对应本机调用` : "");
  const current = report.sessions.find(item => item.id === report.selected);
  drawSessions(report);
  $("session-caption").textContent = $("only").checked && current ? current.title : "会话";
  lastReport = report;
  const sum = report.all;
  const shownDays = seriesOf(report);
  $("range-note").textContent = shownDays.length ? `${shownDays[0].day} 至 ${shownDays.at(-1).day}` : "";
  $("session-trigger").title = current?.title || "选择会话";
  const avg = sum.priced ? sum.usd / sum.priced : null;
  tiles([
    ["请求次数", num(sum.calls), "已计价平均 " + usd(avg), "calls"],
    ["累计 Token", short(sum.total), `输出 ${short(sum.output)} · 缓存命中 ${pct(sum.hit)}`, "total"],
    ["API 参考费用", usd(sum.usd),
      cny(sum.cny) + " · 已计价 " + pct(ratio(sum.priced_tokens, sum.total))
        + (sum.unpriced ? " · " + num(sum.unpriced) + " 次未计入" : ""), "usd"],
  ], seriesOf(report));
  $("tiles").children[1].title = `缓存读取 ${num(sum.cached)} · 缓存写入 ${num(sum.written)} · 缓存参考节省 ${usd(sum.savings)}`;
  $("coverage").textContent = "本机桌面端 · UTC+08:00 · " + num(report.scanned) + " 个会话库"
    + (report.range[0] ? " · " + report.range.join(" 至 ") : "")
    + (report.unreadable ? " · " + num(report.unreadable) + " 个库暂未读到" : "");
  $("pricing").textContent = (report.fx.pending
    ? "正在更新历史汇率，暂用本地记录。"
    : !report.fx.available ? "暂未获取历史汇率，人民币金额留空。"
    : (report.fx.fallback ? "汇率接口不可用，已按离线兜底汇率折算；" : "")
      + "参考费用为 API 等值估算，未匹配公开价格的模型仍计入 Token 总量。");
  const sources = Object.values(report.price_sources || {});
  const sourcesLine = $("pricing-sources");
  sourcesLine.hidden = !sources.length;
  sourcesLine.textContent = sources.map(source => source.name + " · "
    + (source.checked ? "核验于 " + source.checked : "快照 " + source.bundled)
    + (source.failed ? "（本次核验失败）" : "")).join("　");
  const latestFx = $("latest-fx");
  latestFx.hidden = !report.latest_fx;
  if (report.latest_fx) {
    latestFx.textContent = "悬停卡片参考汇率 · 1 USD = " + report.latest_fx.rate + " CNY · " + report.latest_fx.date;
  }
  const rows = seriesOf(report);
  if (view === "daily") {
    drawUsageChart();
    shares(report.models);
    drawHeatmap("health");
  }
  renderTable(report, rows);
}

function dashboardFilters() {
  return {start: $("start").value, end: $("end").value, conversation: follow ? "" : wanted,
    only: $("only").checked, hours: windowHours, day: windowDay, health_window: healthWindow,
    project: $("project").value, cycle: cycleActive ? $("cycle").value : "", quota_group: cycleActive ? $("quota-group").value : "",
    comparison_view: view === "models", request_view: view === "recent", quota_view: view === "quota", request_model: view === "recent" ? $("request-model").value : "",
    request_status: view === "recent" ? $("request-status").value : "", request_page: view === "recent" ? requestPage : 0};
}

async function update(showStatus = true) {
  if (loading) {
    pending ||= showStatus;
    return;
  }
  loading = true;
  if (showStatus) $("state").textContent = "正在读取…";
  const filters = dashboardFilters();
  const current = () => !disposed && JSON.stringify(filters) === JSON.stringify(dashboardFilters());
  try {
    const result = await load(filters, lastReport ? null : cached => {
      if (!current()) return;
      draw(cached);
      $("state").textContent = "正在刷新…";
    });
    if (!current()) return;
    draw(result);
    $("state").textContent = "更新于 " + stamp(new Date().toISOString());
  } catch (error) {
    if (current()) $("state").textContent = (lastReport ? "刷新失败 · " : "读取失败 · ") + error.message;
  } finally {
    loading = false;
    if (pending && !disposed) {
      pending = false;
      update();
    }
  }
}

function selectProject() {
  follow = true;
  wanted = "";
  requestPage = 0;
  heatmaps["usage-heat"].page = heatmaps.health.page = 0;
  update();
}
$("project").addEventListener("change", selectProject);
for (const field of [$("request-model"), $("request-status"), $("quota-group"), $("cycle")]) {
  field.addEventListener("change", () => { requestPage = 0; update(); });
}
$("request-back").addEventListener("click", () => { requestPage -= 1; update(); });
$("request-next").addEventListener("click", () => { requestPage += 1; update(); });

$("session-search").addEventListener("input", () => { if (lastReport) drawSessions(lastReport); });
$("session-filters").addEventListener("toggle", event => {
  if (event.newState === "open") {
    $("session-search").value = "";
    if (lastReport) drawSessions(lastReport);
    $("session-search").focus({preventScroll:true});
  }
});
$("session").addEventListener("change", event => {
  wanted = event.target.value;
  follow = !wanted;
  requestPage = 0;
  heatmaps["usage-heat"].page = heatmaps.health.page = 0;
  update();
});
$("filter").addEventListener("click", () => {
  heatmaps["usage-heat"].page = 0;
  update();
});
$("refresh").addEventListener("click", () => update());
const releaseCheck = $("update-check");
const installer = $("update-install");
let updateVersion;
if (window.__agyUsageStatus?.sendLocalAction) {
  releaseCheck.hidden = false;
  const note = $("update-note");
  releaseCheck.addEventListener("click", async () => {
    releaseCheck.disabled = true;
    $("update-panel").hidden = false;
    installer.hidden = true;
    note.textContent = "正在检查 GitHub 发行版…";
    try {
      const result = await window.__agyUsageStatus.sendLocalAction("update-check", {});
      updateVersion = result.latest;
      const status = {installing:"正在应用更新", installed:"上次更新成功", "rolled-back":"上次更新已回滚",
        failed:result.update?.error || "上次更新失败"}[result.update?.state];
      note.textContent = result.error || `本机 v${result.current} · GitHub v${result.latest}${status ? " · " + status : ""}`;
      if (result.available && result.update?.state !== "installing") {
        installer.textContent = "校验并安装 v" + result.latest;
        installer.hidden = false;
      }
    } finally { releaseCheck.disabled = false; }
  });
  installer.addEventListener("click", async () => {
    installer.disabled = true;
    note.textContent = "正在下载并校验安装包…";
    try {
      const result = await window.__agyUsageStatus.sendLocalAction("update-install", {version:updateVersion});
      note.textContent = result.error || "插件正在重新加载，可重新打开用量看板。";
      if (result.installing) installer.hidden = true;
    } finally { installer.disabled = false; }
  });
}
$("only").addEventListener("change", () => {
  heatmaps["usage-heat"].page = heatmaps.health.page = 0;
  update();
});
for (const [prefix, state] of Object.entries(heatmaps)) {
  $(prefix + "-options").addEventListener("change", event => {
    const input = event.target;
    if (input.checked) state.selected.add(input.value);
    else state.selected.delete(input.value);
    drawHeatmap(prefix);
  });
  $(prefix + "-all").addEventListener("click", () => {
    state.selected.clear();
    drawHeatmap(prefix);
  });
}
root.querySelectorAll("[data-health-window]").forEach(button => button.addEventListener("click", () => {
  healthWindow = button.dataset.healthWindow;
  heatmaps.health.page = 0;
  root.querySelectorAll("[data-health-window]").forEach(control =>
    control.setAttribute("aria-pressed", String(control === button)));
  update();
}));
root.querySelectorAll("[data-metric]").forEach(button => button.addEventListener("click", () => {
  metric = button.dataset.metric;
  root.querySelectorAll("[data-metric]").forEach(control =>
    control.setAttribute("aria-pressed", String(control === button)));
  drawUsageChart();
  if (lastReport && view === "projects") renderTable(lastReport);
}));
root.querySelectorAll("[data-chart-mode]").forEach(button => button.addEventListener("click", () => {
  chartMode = button.dataset.chartMode;
  root.querySelectorAll("[data-chart-mode]").forEach(control =>
    control.setAttribute("aria-pressed", String(control === button)));
  drawUsageChart();
}));
const viewTabs = [...root.querySelectorAll("[data-view]")];
function setView(next) {
  view = next;
  const active = viewTabs.find(control => control.dataset.view === view);
  for (const control of viewTabs) {
    control.setAttribute("aria-selected", String(control === active));
    control.tabIndex = control === active ? 0 : -1;
  }
  $("overview-panel").hidden = view !== "daily";
  $("detail-panel").hidden = view === "daily";
  if (view !== "daily") {
    $("detail-panel").setAttribute("aria-labelledby", active.id);
    $("detail-title").textContent = active.textContent;
  }
}
viewTabs.forEach(button => button.addEventListener("click", () => {
  setView(button.dataset.view);
  if (lastReport && view === "daily") draw(lastReport);
  else if (lastReport) renderTable(lastReport);
  if (view === "recent" || view === "quota" || view === "models" || loading) update();
}));
$("views").addEventListener("keydown", event => {
  const i = viewTabs.indexOf(event.target);
  if (i < 0) return;
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    if (!event.repeat) viewTabs[i].click();
    return;
  }
  const next = {ArrowLeft:(i + viewTabs.length - 1) % viewTabs.length, ArrowRight:(i + 1) % viewTabs.length,
    Home:0, End:viewTabs.length - 1}[event.key];
  if (next == null) return;
  event.preventDefault();
  for (const [index, control] of viewTabs.entries()) control.tabIndex = index === next ? 0 : -1;
  viewTabs[next].focus();
});
$("project-sort").addEventListener("change", () => { if (lastReport) renderTable(lastReport); });
$("gemini-task").addEventListener("change", () => { if (lastReport) drawComparison(lastReport); });
function chooseRange() {
  const range = $("date-range").value;
  cycleActive = range === "cycle";
  $("quota-controls").hidden = !cycleActive;
  $("custom-range").hidden = range !== "custom";
  requestPage = heatmaps["usage-heat"].page = 0;
  windowDay = range === "today";
  windowHours = windowDay || range === "24h" ? 24 : 0;
  if (range === "custom") return;
  setDateBounds(range);
  update();
}
function setDateBounds(range) {
  if (range === "custom") return;
  const end = new Date(localDate.format(new Date()) + "T00:00:00Z");
  const first = new Date(end);
  if (range === "week") first.setUTCDate(first.getUTCDate() - (first.getUTCDay() + 6) % 7);
  else if (range === "month") first.setUTCDate(1);
  else if (range === "previous-month") {
    end.setUTCDate(0);
    first.setUTCMonth(first.getUTCMonth() - 1, 1);
  } else if (Number(range) > 0) first.setUTCDate(first.getUTCDate() - Number(range) + 1);
  else {
    $("start").value = $("end").value = "";
    return;
  }
  $("start").value = first.toISOString().slice(0, 10);
  $("end").value = end.toISOString().slice(0, 10);
}
$("date-range").addEventListener("change", chooseRange);
update();
const timer = setInterval(() => {
  if (!document.hidden) {
    setDateBounds($("date-range").value);
    update(false);
  }
}, 15000);
return {dispose() { disposed = true; clearInterval(timer); }};
}

if (window.__agyUsageStatus) {
  window.__agyUsageStatus.createDashboard = createDashboard;
  window.__agyUsageStatus.dashboardVersion = VERSION;
} else if (document.getElementById("session")) {
  createDashboard(document, async filters => {
    const query = new URLSearchParams({...filters, only: filters.only ? "1" : "0",
      day: filters.day ? "1" : "0", comparison_view: filters.comparison_view ? "1" : "0", request_view: filters.request_view ? "1" : "0", quota_view: filters.quota_view ? "1" : "0", fx: "1"});
    const response = await fetch("data?" + query);
    const data = await response.json();
    if (!response.ok) throw new Error(data.error);
    return data;
  }, new URLSearchParams(location.search).get("conversation"));
}
})();
