const $ = (id) => document.getElementById(id);

const POLL_STATUS_MS = 2500;
const POLL_VMS_MS = 5000;
const HISTORY = 60; // samples kept for each chart: five minutes

// Stages that work on the VMs, and the role they are limited to (if any)
const STAGE_TARGETS = {
  terraform: null,
  nat: null,
  vm: null,
  k3s: "k3s",
  docker: "docker",
  openfaas: "k3s",
  destroy_nat: null,
  destroy_tf: null,
};
const SERVICES = { k3s: "K3s", docker: "Docker", openfaas: "OpenFaaS" };
const SERVICE_STATES = {
  completed: "installed by the last deployment",
  running: "installing",
  failed: "failed on at least one VM in the last deployment",
};

let run = { running: false, stages: [], logs: [] };
let inventory = { configured: true, host: "", vms: [] };
let power = {}; // VM id -> true if running, false if stopped
let selectedStage = null;
let lastRun = "";
let lastTopology = "";
const history = new Map(); // VM id -> [{ time, cpu, mem }]

/** Create an HTML element; text is never parsed as markup. */
function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

/** Create an SVG element. */
function svg(tag, attributes = {}, ...children) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  Object.entries(attributes).forEach(([key, value]) =>
    node.setAttribute(key, value)
  );
  node.append(...children);
  return node;
}

// --- Run status -----------------------------------------------------------

async function refreshRun() {
  try {
    const response = await fetch("/api/status");
    if (!response.ok) throw new Error(`Status ${response.status}`);
    const text = await response.text();
    if (text !== lastRun) {
      lastRun = text;
      run = JSON.parse(text);
      renderStages();
      renderLog();
      renderTopology();
    }
    renderControls();
  } catch (err) {
    console.error(err);
    showStatus("Can't reach the dashboard server. Is it still running?", true);
  }
}

function showStatus(text, isError = false) {
  // Unchanged text must not be announced again by screen readers
  if ($("runStatus").textContent !== text) $("runStatus").textContent = text;
  $("runStatus").classList.toggle("error", isError);
}

function renderControls() {
  $("startBtn").disabled = run.running;
  $("destroyBtn").disabled = run.running;
  const name = run.mode === "destroy" ? "Destroy" : "Deployment";
  if (run.running) {
    showStatus(`${name} running…`);
  } else if (!run.finished_at) {
    showStatus("Idle");
  } else if (run.return_code === 0) {
    showStatus(`${name} completed`);
  } else {
    showStatus(`${name} failed. Check the activity log.`, true);
  }
}

async function launch(url, name) {
  $("startBtn").disabled = true;
  $("destroyBtn").disabled = true;
  showStatus(`Starting ${name}…`);
  try {
    const response = await fetch(url, {
      method: "POST",
      headers: { "X-Requested-With": "fetch" },
    });
    // 409: another run is in progress, the refresh below will show it
    if (!response.ok && response.status !== 409) {
      throw new Error(`Status ${response.status}`);
    }
    await refreshRun();
  } catch (err) {
    console.error(err);
    showStatus(`Could not start the ${name}.`, true);
    $("startBtn").disabled = false;
    $("destroyBtn").disabled = false;
  }
}

// --- Stages ---------------------------------------------------------------

function stageIcon(status) {
  const icon = svg("svg", {
    viewBox: "0 0 42 42",
    class: "stage-icon",
    "aria-hidden": "true",
  });
  if (status === "running") {
    for (let i = 0; i < 12; i += 1) {
      icon.append(
        svg("path", {
          d: "M21 4v8",
          stroke: "currentColor",
          "stroke-width": 3,
          "stroke-linecap": "round",
          opacity: 0.15 + (0.85 * i) / 11,
          transform: `rotate(${i * 30} 21 21)`,
        })
      );
    }
    return icon;
  }
  const marks = {
    completed: "M12 22l6 6 12-13",
    failed: "M14 14l14 14M28 14L14 28",
    skipped: "M13 21h16",
  };
  const solid = status === "completed" || status === "failed";
  icon.append(
    svg("circle", {
      cx: 21,
      cy: 21,
      r: 19,
      fill: solid ? "currentColor" : "none",
      stroke: "currentColor",
      "stroke-width": 2.5,
    })
  );
  if (marks[status]) {
    icon.append(
      svg("path", {
        d: marks[status],
        fill: "none",
        stroke: solid ? "var(--surface)" : "currentColor",
        "stroke-width": 3.5,
        "stroke-linecap": "round",
        "stroke-linejoin": "round",
      })
    );
  }
  return icon;
}

function stageNote(stage) {
  const current = stage.tasks.find((task) => task.status === stage.status);
  if (stage.status === "running") return current?.label ?? "In progress…";
  if (stage.status === "failed") return `Failed: ${current?.label ?? "see log"}`;
  return stage.status === "skipped" ? "Not run" : "";
}

function renderStages() {
  const container = $("stages");
  const ids = run.stages.map((stage) => stage.id).join();
  if (container.dataset.ids !== ids) {
    container.dataset.ids = ids;
    selectedStage = null;
    container.replaceChildren(
      ...run.stages.map((stage) => {
        const card = el("button", { type: "button", className: "stage" });
        card.setAttribute("aria-controls", "stageDetail");
        card.addEventListener("click", () => {
          selectedStage = selectedStage === stage.id ? null : stage.id;
          renderStages();
        });
        return card;
      })
    );
  }
  // The cards are updated in place, to keep the keyboard focus
  run.stages.forEach((stage, i) => {
    const card = container.children[i];
    if (card.dataset.status !== stage.status) {
      card.dataset.status = stage.status;
      card.replaceChildren(
        stageIcon(stage.status),
        el("span", { textContent: stage.title }),
        el("span", { className: "stage-note" })
      );
    }
    card.lastChild.textContent = stageNote(stage);
    card.setAttribute("aria-expanded", selectedStage === stage.id);
    card.setAttribute(
      "aria-label",
      `${stage.title}: ${stage.status}. ${stageNote(stage)}`
    );
  });
  renderStageDetail();
}

function renderStageDetail() {
  const stage = run.stages.find(({ id }) => id === selectedStage);
  $("stageDetail").hidden = !stage;
  if (!stage) return;
  const marks = { completed: "✓", running: "●", failed: "✕", skipped: "–" };
  const tasks = stage.tasks.map((task) => {
    const mark = el("span", { textContent: marks[task.status] ?? "○" });
    const item = el("li", { title: task.status }, mark, task.label);
    item.dataset.status = task.status;
    return item;
  });
  $("stageDetail").replaceChildren(
    el("h3", { textContent: stage.title }),
    el("p", { className: "muted", textContent: stage.description }),
    el("ul", {}, ...tasks)
  );
}

// --- Log ------------------------------------------------------------------

// [pattern, class, colour the whole line instead of the matching part]
const LOG_STYLES = [
  [/^(TASK|PLAY RECAP|PLAY|RUNNING HANDLER)\b/, "task"],
  [/^(fatal|failed|error)\b|^\[ERROR\]|exited with code/i, "bad", true],
  [/^changed\b|^\[WARNING\]/, "warn", true],
  [/^ok\b|^\[(INFO|SUCCESS)\]/, "good"],
  [/^\[ANSIBLE\]/, "task"],
  [/^\S+:(?= .*(Creat|Destr|Modif))/, "good"],
];

function logLine(raw) {
  const text = raw.replace(/\s*\*{3,}$/, "");
  for (const [pattern, className, wholeLine] of LOG_STYLES) {
    const match = text.match(pattern);
    if (match) {
      const end = wholeLine ? text.length : match.index + match[0].length;
      return [
        el("span", { className, textContent: text.slice(0, end) }),
        `${text.slice(end)}\n`,
      ];
    }
  }
  return [`${text}\n`];
}

function renderLog() {
  const log = $("logOutput");
  // Follow the output, unless the user scrolled up to read something
  const atEnd = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
  log.replaceChildren(
    ...(run.logs.length
      ? run.logs.flatMap(logLine)
      : ["The output of the deployment will appear here."])
  );
  if (atEnd) log.scrollTop = log.scrollHeight;
}

// --- Topology -------------------------------------------------------------

/** Place half of the VMs on each side of the host, in columns. */
function layout(vms) {
  const rows = vms.length <= 6 ? 3 : vms.length <= 16 ? 4 : 6;
  const left = Math.floor(vms.length / 2);
  const sides = [vms.slice(0, left), vms.slice(left)];
  const columns = Math.ceil(sides[1].length / rows);
  const tallest = Math.min(rows, sides[1].length);
  const width = 2 * (columns * 220 + 200);
  const height = Math.max(300, tallest * 160 + 40);
  const nodes = sides.flatMap((side, sideIndex) =>
    side.map((vm, i) => {
      const direction = sideIndex ? 1 : -1;
      const column = Math.floor(i / rows);
      const inColumn = Math.min(rows, side.length - column * rows);
      return {
        vm,
        direction,
        x: width / 2 + direction * (230 + column * 220),
        y: height / 2 - 20 + ((i % rows) - (inColumn - 1) / 2) * 160,
      };
    })
  );
  return { width, height, nodes, host: { x: width / 2, y: height / 2 - 20 } };
}

function serviceIcon(service, x, y, size) {
  const status = run.stages.find(({ id }) => id === service)?.status;
  const state = SERVICE_STATES[status];
  const name = SERVICES[service];
  const group = svg("g", {}, svg("title", {}, state ? `${name}: ${state}` : name));
  group.append(
    svg("use", {
      href: `#i-${service}`,
      x: x - size / 2,
      y: y - size / 2,
      width: size,
      height: size,
      class: "icon",
    })
  );
  if (state) {
    group.append(
      svg("circle", {
        cx: x + size / 2,
        cy: y - size / 2 + 3,
        r: 6,
        class: `dot ${status}`,
      })
    );
  }
  const label = svg("text", { x, y: y + size / 2 + 13, class: "small" }, name);
  group.append(label);
  return group;
}

function vmDetail(vm) {
  if (!vm.created) return "Not created yet";
  const state = { true: "Running", false: "Stopped" }[power[vm.id]];
  return [vm.ip, state].filter(Boolean).join(", ") || `ID ${vm.id}`;
}

function drawVm({ vm, x, y, direction }) {
  const group = svg("g", { class: vm.created ? "node" : "node planned" });
  const name = vm.name.length > 22 ? `${vm.name.slice(0, 21)}…` : vm.name;
  group.append(
    svg("title", {}, `${vm.name}: ${vmDetail(vm)}`),
    svg("circle", { cx: x, cy: y, r: 48, class: "ring" }),
    svg("text", { x, y: y + 68 }, name),
    svg("text", { x, y: y + 86, class: "detail" }, vmDetail(vm))
  );
  if (SERVICES[vm.role]) group.append(serviceIcon(vm.role, x, y - 8, 38));
  if (vm.role === "k3s") {
    group.append(serviceIcon("openfaas", x + direction * 85, y - 8, 34));
  }
  return group;
}

function drawEdge({ vm, x, y }, host, active) {
  const length = Math.hypot(x - host.x, y - host.y);
  const [dx, dy] = [(x - host.x) / length, (y - host.y) / length];
  const from = [host.x + dx * 52, host.y + dy * 52];
  const to = [x - dx * (active ? 58 : 48), y - dy * (active ? 58 : 48)];
  const path = `M${from}L${to}`;
  const kind = active ? "active" : vm.created ? "" : "planned";
  const edge = svg("path", { d: path, class: `edge ${kind}` });
  if (!active) return [edge];
  edge.setAttribute("marker-end", "url(#arrow)");
  const motion = { dur: "1.6s", repeatCount: "indefinite", path };
  return [
    edge,
    svg("circle", { r: 6, class: "traffic" }, svg("animateMotion", motion)),
  ];
}

function renderTopology() {
  const { host, vms, configured } = inventory;
  const running = run.running
    ? run.stages.find(({ status }) => status === "running")?.id
    : null;
  const statuses = run.stages.map(({ id, status }) => [id, status]);
  const key = JSON.stringify([inventory, power, statuses, running]);
  if (key === lastTopology) return; // would restart the animations
  lastTopology = key;

  const isActive = (vm) =>
    running in STAGE_TARGETS &&
    [null, vm.role].includes(STAGE_TARGETS[running]);
  const { width, height, nodes, host: center } = layout(vms);
  const created = vms.filter((vm) => vm.created).length;
  const drawing = svg("svg", {
    viewBox: `0 0 ${width} ${height}`,
    width,
    height,
    role: "img",
    "aria-label":
      `Proxmox host. VMs created: ${created}, ` +
      `to be created: ${vms.length - created}.`,
  });
  const arrow = {
    id: "arrow",
    viewBox: "0 0 10 10",
    refX: 2,
    refY: 5,
    markerWidth: 4.5,
    markerHeight: 4.5,
    orient: "auto",
  };
  drawing.append(
    svg(
      "defs",
      {},
      svg("marker", arrow, svg("path", { d: "M0 0L10 5L0 10z", class: "arrow" }))
    ),
    ...nodes.flatMap((node) => drawEdge(node, center, isActive(node.vm))),
    svg(
      "g",
      { class: "node" },
      svg("circle", { cx: center.x, cy: center.y, r: 52, class: "ring" }),
      svg("use", {
        href: "#i-proxmox",
        x: center.x - 30,
        y: center.y - 30,
        width: 60,
        height: 60,
      }),
      svg("text", { x: center.x, y: center.y + 72 }, "Proxmox host"),
      svg("text", { x: center.x, y: center.y + 90, class: "detail" }, host)
    ),
    ...nodes.map(drawVm)
  );
  const box = $("topology");
  const resized = box.firstChild?.getAttribute("width") !== String(width);
  box.replaceChildren(drawing);
  // Show the host first if the drawing does not fit
  if (resized) box.scrollLeft = (box.scrollWidth - box.clientWidth) / 2;
  if (!configured) {
    $("topology").append(
      el("p", {
        className: "muted",
        textContent:
          "Copy terraform.tfvars.example to terraform.tfvars and edit it " +
          "to see the planned VMs here.",
      })
    );
  }
}

// --- VMs and metrics ------------------------------------------------------

async function refreshVms() {
  try {
    const response = await fetch("/api/vms");
    if (!response.ok) throw new Error(`Status ${response.status}`);
    inventory = await response.json();
    await refreshMetrics();
  } catch (err) {
    console.error(err); // keep showing the last known state
  }
  renderTopology();
}

async function refreshMetrics() {
  let message = "Metrics appear here once the VMs exist.";
  let vms = [];
  if (inventory.vms.some((vm) => vm.created)) {
    const payload = await (await fetch("/api/vm-metrics")).json();
    vms = payload.vms ?? [];
    message = payload.available ? "" : payload.message;
  }
  power = Object.fromEntries(vms.map((vm) => [vm.id, vm.online]));
  $("metricsStatus").textContent = message;
  $("metricsStatus").hidden = !message;
  $("metrics").replaceChildren(...vms.map(renderVmMetrics));
}

function renderVmMetrics(vm) {
  const state = vm.online ? "Running" : "Stopped";
  const beat = svg("svg", { viewBox: "0 0 40 26", "aria-hidden": "true" });
  beat.append(
    svg("path", {
      d: vm.online ? "M1 14h10l4-12 7 22 5-15 3 5h9" : "M1 14h38",
      fill: "none",
      "stroke-width": 3,
      "stroke-linejoin": "round",
      "stroke-linecap": "round",
    })
  );
  const block = el(
    "section",
    { className: "vm-metrics" },
    el(
      "header",
      {},
      el("h3", { textContent: vm.name }),
      el(
        "span",
        { className: `heartbeat${vm.online ? " online" : ""}` },
        beat,
        state
      )
    )
  );
  if (!vm.online) {
    history.delete(vm.id);
    return block;
  }
  const samples = history.get(vm.id) ?? [];
  samples.push({ time: new Date(), cpu: vm.cpu_pct, mem: vm.mem.used_pct });
  history.set(vm.id, samples.slice(-HISTORY));
  const gb = (bytes) => (bytes / 1024 ** 3).toFixed(1);
  const total = `${gb(vm.mem.used_bytes)} of ${gb(vm.mem.total_bytes)} GB`;
  block.append(
    renderChart("CPU", history.get(vm.id), "cpu"),
    renderChart("RAM", history.get(vm.id), "mem", total)
  );
  return block;
}

/** A percentage over time, always on a 0-100 scale. */
function renderChart(name, samples, key, note = "") {
  const last = HISTORY - 1;
  const offset = HISTORY - samples.length; // the newest sample is on the right
  const percent = (value) => `${name}: ${Math.round(value)}%`;
  const latest = percent(samples[samples.length - 1][key]);
  const points = samples.map((s, i) => `${offset + i} ${100 - s[key]}`);
  const line = `M${points.join("L")}`;
  const peak = Math.round(Math.max(...samples.map((s) => s[key])));
  const cursor = svg("line", { y1: 0, y2: 100, visibility: "hidden" });
  const chart = svg(
    "svg",
    {
      class: "spark",
      viewBox: `0 -3 ${last} 103`,
      preserveAspectRatio: "none",
      role: "img",
      "aria-label": `${latest}, peak ${peak}% in the last five minutes`,
    },
    svg("path", { class: "area", d: `${line}L${last} 100L${offset} 100z` }),
    svg("path", { class: "line", d: line }),
    cursor
  );
  const value = el("span", { textContent: latest });
  const detail = el("span", { className: "muted", textContent: note });
  chart.addEventListener("pointermove", (event) => {
    const box = chart.getBoundingClientRect();
    const x = Math.round(((event.clientX - box.left) / box.width) * last);
    const index = Math.min(Math.max(x - offset, 0), samples.length - 1);
    value.textContent = percent(samples[index][key]);
    detail.textContent = samples[index].time.toLocaleTimeString();
    cursor.setAttribute("x1", offset + index);
    cursor.setAttribute("x2", offset + index);
    cursor.setAttribute("visibility", "visible");
  });
  chart.addEventListener("pointerleave", () => {
    value.textContent = latest;
    detail.textContent = note;
    cursor.setAttribute("visibility", "hidden");
  });
  return el(
    "div",
    { className: "metric" },
    el("div", { className: "metric-label" }, value, detail),
    chart
  );
}

// --- Theme and start-up ---------------------------------------------------

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  $("themeToggle").textContent = theme === "dark" ? "Light mode" : "Dark mode";
}

const prefersDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
applyTheme(
  localStorage.getItem("psd-theme") ?? (prefersDark ? "dark" : "light")
);
$("themeToggle").addEventListener("click", () => {
  const { theme } = document.documentElement.dataset;
  const next = theme === "dark" ? "light" : "dark";
  localStorage.setItem("psd-theme", next);
  applyTheme(next);
});

$("startBtn").addEventListener("click", () => launch("/api/run", "deployment"));
$("destroyBtn").addEventListener("click", () => {
  const vms = inventory.vms.filter((vm) => vm.created).length;
  if (confirm(`Destroy the infrastructure? VMs to delete: ${vms}.`)) {
    launch("/api/destroy", "destroy");
  }
});

refreshRun();
refreshVms();
setInterval(refreshRun, POLL_STATUS_MS);
setInterval(refreshVms, POLL_VMS_MS);
