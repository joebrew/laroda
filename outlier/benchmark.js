const files = [
  "py/analytics/__init__.py",
  "py/analytics/engine.py",
  "py/app/__init__.py",
  "py/app/parsing.py",
  "py/benchmarks/wt_u23_norms.json",
  "py/runner.py",
];

const calls = [];

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function pace() {
  const now = performance.now();
  while (calls.length && now - calls[0] > 1000) calls.shift();
  if (calls.length >= 8) {
    await sleep(1000 - (now - calls[0]) + 25);
  }
  calls.push(performance.now());
}

function setStatus(text) {
  const node = document.querySelector("#status");
  if (node) node.textContent = text;
}

async function icu(apiKey, path, params) {
  const url = new URL("https://intervals.icu" + path);
  Object.entries(params || {}).forEach(([key, value]) => url.searchParams.set(key, value));
  const authorization = "Basic " + btoa("API_KEY:" + apiKey);
  for (let attempt = 0; attempt < 5; attempt += 1) {
    await pace();
    const response = await fetch(url, {
      headers: { Authorization: authorization, Accept: "application/json" },
    });
    if (response.status === 429) {
      const retryAfter = Number.parseInt(response.headers.get("Retry-After") || "1", 10);
      await sleep(((Number.isFinite(retryAfter) ? retryAfter : 1) + 1) * 1000);
      continue;
    }
    if (response.status === 401) throw new Error("Intervals.icu rejected that API key.");
    if (!response.ok) throw new Error(`Intervals.icu returned ${response.status} for ${path}.`);
    return response.json();
  }
  throw new Error("Intervals.icu kept rate-limiting the requests.");
}

function qualifying(activity) {
  const kind = activity.type;
  if (kind !== "Ride" && kind !== "VirtualRide") return false;
  if (activity.device_watts !== true) return false;
  const moving = Number(activity.moving_time || 0);
  const joules = Number(activity.icu_joules || activity.joules || 0);
  return moving >= 7200 || joules / 1000 >= 2000;
}

function isoDay(date) {
  return date.toISOString().slice(0, 10);
}

async function loadPython() {
  setStatus("Loading the benchmark engine…");
  const pyodide = await loadPyodide();
  await pyodide.loadPackage(["numpy", "pandas"]);
  for (const path of files) {
    const response = await fetch(path);
    if (!response.ok) throw new Error(`Could not load ${path}.`);
    const text = await response.text();
    const target = "/pkg/" + path.slice(3);
    const directory = target.slice(0, target.lastIndexOf("/"));
    const parts = directory.split("/").filter(Boolean);
    let current = "";
    for (const part of parts) {
      current += "/" + part;
      try {
        pyodide.FS.mkdir(current);
      } catch (_error) {
        /* directory already exists */
      }
    }
    pyodide.FS.writeFile(target, text);
  }
  return pyodide;
}

function line(points, xOf, yOf) {
  const drawn = points.filter((point) => point.value !== null && point.value !== undefined);
  if (!drawn.length) return "";
  return drawn.map((point, index) => `${index === 0 ? "M" : "L"}${xOf(point.seconds).toFixed(1)} ${yOf(point.value).toFixed(1)}`).join(" ");
}

function render(report) {
  const metrics = report.metrics;
  const curve = metrics.pillar_b.curve || [];
  const width = 720;
  const height = 320;
  const pad = 36;
  const values = curve.flatMap((point) => [point.fresh_wkg, point.post_30_wkg, point.post_45_wkg, point.p95]).filter((value) => value !== null && value !== undefined);
  const maxY = Math.max(6, ...values) * 1.08;
  const xOf = (seconds) => pad + ((Math.log(seconds) - Math.log(5)) / (Math.log(3600) - Math.log(5))) * (width - pad * 2);
  const yOf = (value) => height - pad - (value / maxY) * (height - pad * 2);
  const series = [
    ["Fresh", "fresh_wkg", "#17602f"],
    ["After 30 kJ/kg", "post_30_wkg", "#1d3a6e"],
    ["After 45 kJ/kg", "post_45_wkg", "#c94d1a"],
    ["U23 p50", "p50", "#8a8a8a"],
  ];
  const paths = series
    .map(([label, key, color]) => {
      const path = line(curve.map((point) => ({ seconds: point.duration_s, value: point[key] })), xOf, yOf);
      return path ? `<path d="${path}" fill="none" stroke="${color}" stroke-width="2.4"/>` : "";
    })
    .join("");
  const labels = curve
    .map((point) => `<text x="${xOf(point.duration_s)}" y="${height - 10}" text-anchor="middle" font-size="11">${point.label}</text>`)
    .join("");
  const weeks = (metrics.pillar_c.weekly || []).filter((week) => week.hours > 0 && week.peak_wkg);
  const dr = metrics.pillar_b.dr_45;
  const root = document.querySelector("#report");
  root.hidden = false;
  root.innerHTML = `
    <p class="kicker">${metrics.cohort || "Reference"} · modeled bands, not an official UCI table</p>
    <h2 class="display">${report.athlete.name}</h2>
    <ul class="kpis">
      <li><span>U23 percentile</span><span>${report.wt_u23_percentile ?? "—"}</span></li>
      <li><span>DR45</span><span>${dr ?? "—"}</span></li>
      <li><span>Elite target</span><span>${metrics.pillar_b.elite_target}</span></li>
      <li><span>Scout composite</span><span>${report.scout_composite_score ?? "—"}</span></li>
      <li><span>Hours / week</span><span>${metrics.pillar_c.avg_weekly_hours}</span></li>
      <li><span>Untapped ceiling</span><span>${metrics.pillar_c.untapped_ceiling ? "Yes" : "No"}</span></li>
    </ul>
    <svg viewBox="0 0 ${width} ${height}" role="img" aria-label="Power duration curve">
      <rect width="${width}" height="${height}" fill="#fff"/>
      ${paths}
      ${labels}
    </svg>
    <p class="legend"><i style="background:#17602f"></i> Fresh <i style="background:#1d3a6e"></i> After 30 kJ/kg <i style="background:#c94d1a"></i> After 45 kJ/kg <i style="background:#8a8a8a"></i> Modeled p50</p>
    <p class="note">${weeks.length} weeks in the last year had a recorded ride. The key stayed in this browser and was sent only to intervals.icu. Nothing was saved on laroda.bike, and this report is not on the scout desk.</p>
    ${metrics.data_quality_flags.length ? `<p class="note">Data checks: ${metrics.data_quality_flags.join(", ")}</p>` : ""}
    ${metrics.warnings.length ? `<p class="note">Notes: ${metrics.warnings.join(", ")}</p>` : ""}
  `;
}

document.querySelector("#connect").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const apiKey = new FormData(form).get("api_key").toString().trim();
  const button = form.querySelector("button");
  button.disabled = true;
  document.querySelector("#report").hidden = true;
  try {
    const newest = new Date();
    const oldest = new Date(newest);
    oldest.setDate(oldest.getDate() - 365);
    const windowParams = { oldest: isoDay(oldest), newest: isoDay(newest) };
    setStatus("Reading the athlete profile…");
    const athlete = await icu(apiKey, "/api/v1/athlete/0");
    setStatus("Fetching 365 days of wellness and rides…");
    const [wellness, activities] = await Promise.all([
      icu(apiKey, "/api/v1/athlete/0/wellness", windowParams),
      icu(apiKey, "/api/v1/athlete/0/activities", windowParams),
    ]);
    const curves = [];
    for (const sport of ["Ride", "VirtualRide"]) {
      setStatus(`Fetching the ${sport} power curve…`);
      curves.push(await icu(apiKey, "/api/v1/athlete/0/power-curves", { curves: "1y,1y-kj0,1y-kj1", type: sport }));
    }
    const rows = Array.isArray(activities) ? activities : activities.activities || activities.list || [];
    const longRides = rows.filter(qualifying);
    const streams = {};
    for (let index = 0; index < longRides.length; index += 1) {
      const ride = longRides[index];
      setStatus(`Reading ride ${index + 1} of ${longRides.length}…`);
      streams[String(ride.id)] = await icu(apiKey, `/api/v1/activity/${ride.id}/streams.json`, {
        types: "watts,heartrate,cadence,altitude,time",
      });
    }
    const pyodide = await loadPython();
    setStatus("Building the benchmark…");
    pyodide.globals.set("payload_json", JSON.stringify({ athlete, wellness, activities, streams, curves }));
    const reportJson = pyodide.runPython(`
import json, sys
sys.path.insert(0, "/pkg")
from runner import build_from_payload
json.dumps(build_from_payload(json.loads(payload_json)))
`);
    render(JSON.parse(reportJson));
    setStatus("Report ready. It exists only in this tab.");
  } catch (error) {
    setStatus(error.message || "The benchmark could not be built.");
  } finally {
    button.disabled = false;
  }
});
