"use strict";

const byId = (id) => document.getElementById(id);
let session, connections, inventory, selected, currentRun;
let scanning = false, loadingConnections = false, revision = 0;
const roles = ["source", "destination"];

const verificationLabels = {none: "Skipped", sample: "Deterministic file sample", file: "SHA-256 of a named file"};
const verificationHints = {
  none: "The handoff still verifies the original backing disk.",
  sample: "Reads up to 96 KiB from up to eight automatically chosen files on each side. Changes outside the sample can go undetected.",
  file: "Both clusters hash the entire chosen file through a read-only mount.",
};

function element(tag, text, style) {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (style) el.className = style;
  return el;
}

function message(text = "") {
  byId("message").hidden = !text;
  byId("message").textContent = text;
}

async function api(path, data) {
  const options = data === undefined ? {} : {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-Migration-Token": session.token},
    body: JSON.stringify(data),
  };
  const res = await fetch(path, options);
  const json = await res.json();
  if (!res.ok) throw new Error(json.error || "Request failed");
  return json;
}

function tab(discovery) {
  byId("discovery").hidden = !discovery;
  byId("runs").hidden = discovery;
  for (const [id, on] of [["discover-tab", discovery], ["runs-tab", !discovery]]) {
    if (on) byId(id).setAttribute("aria-current", "page");
    else byId(id).removeAttribute("aria-current");
  }
}

function definition(items) {
  const dl = element("dl", undefined, "detail-list");
  for (const [label, value] of items) {
    dl.append(element("dt", label), element("dd", value || "—"));
  }
  return dl;
}

function row(name, detail, label, state, active, click) {
  const button = element("button", undefined, active ? "row selected" : "row");
  const title = element("div");
  title.append(element("strong", name), element("span", detail, "secondary"));
  const badge = element("span", label, "badge");
  badge.dataset.state = state;
  button.append(title, badge);
  button.onclick = click;
  return button;
}

function currentRoute() {
  return {source: byId("source-profile").value, sourceNamespace: byId("source").value,
    destination: byId("destination-profile").value, destinationNamespace: byId("destination").value};
}

function scanButton() {
  byId("scan").disabled = !session || loadingConnections || scanning || !Object.values(currentRoute()).every(Boolean);
  byId("scan").textContent = scanning ? "Scanning…" : "Scan source";
}

function clearReview() {
  // An older request may still complete after a route change or a second scan.
  revision++;
  inventory = undefined;
  selected = undefined;
  scanning = false;
  byId("approve").hidden = true;
  byId("count").textContent = "";
  byId("notices").replaceChildren();
  byId("workloads").className = "empty";
  byId("details").className = "empty";
  byId("workloads").textContent = "Scan the source namespace to inventory workloads and storage.";
  byId("details").textContent = "Select a discovered Deployment to review its disk and migration options.";
  scanButton();
}

function setOptions(select, options, preferred, prompt) {
  select.replaceChildren(...options.map(([value, label]) => new Option(label, value)));
  if (options.some(([value]) => value === preferred)) {
    select.value = preferred;
  } else if (options.length !== 1) {
    const placeholder = new Option(prompt, "");
    placeholder.disabled = true;
    select.prepend(placeholder);
    select.value = "";
  }
  select.disabled = !options.length;
}

function profiles(role) {
  return connections[role === "source" ? "sources" : "destinations"];
}

function profile(role) {
  return profiles(role).find(p => p.id === byId(role + "-profile").value);
}

function fillNamespaces(role, previous) {
  const p = profile(role);
  const options = (p?.namespaces || []).map(ns => role === "source"
    ? [ns.name, ns.name + " · " + ns.volumes + (ns.volumes === 1 ? " disk" : " disks")] : [ns, ns]);
  const preferred = options.some(([value]) => value === previous) ? previous : p?.preferred;
  setOptions(byId(role), options, preferred, options.length ? "Select a namespace" : "No namespaces discovered");
  if (role === "destination") {
    byId("hosting").textContent = p?.hosting || "—";
    byId("supervisor-context").textContent = p?.supervisorContext || "";
  }
}

function connectionNotices() {
  const messages = roles.flatMap(role => {
    const p = profile(role);
    return (p?.notices || []).map(n => element("p", p.context + " · " + n, "notice"));
  });
  byId("connection-notices").replaceChildren(...messages);
}

async function loadConnections() {
  if (loadingConnections) return;
  loadingConnections = true;
  const previous = currentRoute();
  clearReview();
  message();
  byId("refresh-connections").disabled = true;
  for (const role of roles) {
    byId(role).disabled = true;
    byId(role + "-profile").disabled = true;
  }
  try {
    connections = await api("/api/connections");
    for (const role of roles) {
      const entries = profiles(role);
      const preferred = entries.find(p => p.id === previous[role]) || entries.find(p => p.namespaces.length) || entries[0];
      const options = entries.map(p => {
        const label = p.label || p.id;
        return [p.id, p.context === label || label === role ? p.context : label + " · " + p.context];
      });
      setOptions(byId(role + "-profile"), options, preferred?.id, "Select a cluster");
      fillNamespaces(role, previous[role] === preferred?.id ? previous[role + "Namespace"] : "");
    }
    connectionNotices();
  } catch (err) {
    connections = undefined;
    for (const role of roles) {
      setOptions(byId(role + "-profile"), [], "", "Connections unavailable");
      setOptions(byId(role), [], "", "No namespaces loaded");
    }
    byId("hosting").textContent = "—";
    byId("supervisor-context").textContent = "";
    byId("connection-notices").replaceChildren();
    message(err.message);
  } finally {
    loadingConnections = false;
    byId("refresh-connections").disabled = false;
    scanButton();
  }
}

for (const role of roles) {
  byId(role + "-profile").onchange = () => {
    fillNamespaces(role);
    connectionNotices();
    clearReview();
    message();
  };
  byId(role).onchange = () => { clearReview(); message(); };
}
byId("refresh-connections").onclick = loadConnections;

function verificationFields() {
  const mode = byId("verification").value;
  const fileSelected = mode === "file";
  byId("file-fields").hidden = !fileSelected;
  byId("file").disabled = !fileSelected;
  byId("file").required = fileSelected;
  byId("checksum").disabled = !fileSelected;
  byId("verification-hint").textContent = verificationHints[mode];
}
byId("verification").onchange = verificationFields;

function showWorkloads() {
  const list = byId("workloads");
  list.className = "";
  list.replaceChildren();
  const items = inventory.workloads;
  byId("count").textContent = String(items.length);
  if (!items.length) list.append(element("p", "No Deployments in this namespace.", "empty"));
  for (const w of items) {
    const status = w.blockers.length ? "Blocked" : "Candidate";
    list.append(row(w.name, w.claims.join(", ") || "No PVC", status, status.toLowerCase(),
      selected === w, () => select(w)));
  }
}

function select(w) {
  selected = w;
  showWorkloads();
  byId("approve").reset();
  verificationFields();
  byId("approve").hidden = !w || !!w.blockers.length;
  byId("approve").querySelector("[type=submit]").disabled = !w?.review;
  byId("filesystem-field").hidden = !w || !!w.filesystem;
  byId("filesystem").required = !!w && !w.filesystem;
  const details = byId("details");
  details.className = "";
  details.replaceChildren();
  if (!w) {
    details.textContent = "Select a discovered Deployment to review its disk and migration options.";
    return;
  }
  details.append(element("h3", w.name), definition([
    ["Source replicas", String(w.replicas)], ["Claim", w.claims.join(", ")],
    ["Volume", [w.capacity, w.filesystem, w.storageClass].filter(Boolean).join(" · ")],
  ]));
  if (w.pvcUID || w.fcd) {
    const identifiers = element("details", undefined, "storage-ids");
    identifiers.append(element("summary", "Storage identifiers"), definition([
      ["Source PVC UID", w.pvcUID], ["FCD UUID", w.fcd],
    ]));
    details.append(identifiers);
  }
  if (w.blockers.length) {
    const ul = element("ul", undefined, "issues");
    w.blockers.forEach(reason => ul.append(element("li", reason)));
    details.append(ul);
  }
  const choices = byId("snapshot");
  choices.replaceChildren();
  for (const name of inventory.snapshotClasses) choices.add(new Option(name, name));
  if (!choices.length) choices.add(new Option("No compatible snapshot class discovered", ""));
}

byId("scan").onclick = async () => {
  if (scanning) return;
  clearReview();
  const atStart = revision;
  scanning = true;
  scanButton();
  message();
  try {
    const result = await api("/api/discovery?" + new URLSearchParams(currentRoute()));
    if (atStart !== revision) return;
    inventory = result;
    const notices = inventory.routeBlockers.map(reason => "Approval unavailable. " + reason).concat(inventory.notices);
    byId("notices").replaceChildren(...notices.map(n => element("p", n, "notice")));
    select(inventory.workloads.find(w => !w.blockers.length) || inventory.workloads[0]);
  } catch (err) {
    if (atStart !== revision) return;
    byId("details").textContent = "Scan again after resolving the connection problem.";
    byId("count").textContent = "";
    message(err.message);
  } finally {
    if (atStart === revision) {
      scanning = false;
      scanButton();
    }
  }
};

byId("approve").onsubmit = async event => {
  event.preventDefault();
  if (!selected?.review) return;
  const button = event.submitter;
  button.disabled = true;
  message();
  try {
    const verification = byId("verification").value;
    const file = verification === "file" ? {file: byId("file").value, expectedSHA256: byId("checksum").value} : {};
    const run = await api("/api/runs", {
      route: inventory.route, workload: selected.name, review: selected.review, verification, ...file,
      filesystem: byId("filesystem").value, snapshotClass: byId("snapshot").value,
      protected: byId("protected").checked,
    });
    currentRun = run.id;
    tab(false);
    await refresh();
  } catch (err) { message(err.message); }
  finally { button.disabled = !selected?.review; }
};

function showRuns() {
  const list = byId("history"), detail = byId("run-details");
  list.replaceChildren();
  detail.replaceChildren();
  if (!session.runs.length) {
    list.append(element("p", "No migration runs yet.", "empty"));
    detail.textContent = "Approved migrations and their evidence will appear here.";
    return;
  }
  const active = session.runs.find(r => r.id === currentRun) || session.runs[0];
  currentRun = active.id;
  for (const r of session.runs) {
    list.append(row(r.workload.name, new Date(r.created).toLocaleString(), r.stage,
      r.state, r === active, () => { currentRun = r.id; showRuns(); }));
  }
  const items = [["Run", active.id], ["Current stage", active.stage]];
  if (active.endpoints) {
    for (const [label, endpoint] of [["Source", active.endpoints.source], ["Destination", active.endpoints.destination]]) {
      items.push([label, endpoint.context + " / " + endpoint.namespace]);
    }
  }
  const mode = active.verification || (active.file ? "file" : "none");
  const verified = active.bindingVerified || ["ready", "complete"].includes(active.state);
  items.push(["Backing disk", verified ? "Verified at handoff" : "Awaiting verification"],
    ["Content check", verificationLabels[mode]]);
  if (mode === "file") {
    items.push(["Verification file", active.file], ["Source SHA-256", active.sourceSHA256],
      ["Destination SHA-256", active.destinationSHA256]);
  } else if (mode === "sample") {
    for (const [label, sample] of [["Source sample", active.sourceSample], ["Destination sample", active.destinationSample]]) {
      if (sample) items.push([label, sample.files + " file(s), " + sample.bytes + " bytes · " + sample.sha256]);
    }
  }
  detail.append(element("h3", active.workload.name), definition(items));
  if (active.error) detail.append(element("p", active.error, "notice"));
  const timeline = element("ol", undefined, "timeline");
  for (const event of active.events) {
    const entry = element("li", event.stage);
    entry.append(element("time", new Date(event.time).toLocaleTimeString()));
    timeline.append(entry);
  }
  detail.append(timeline);
  if (active.state === "ready") {
    const action = element("button", active.workload.replicas ? "Start destination workload" : "Sign off at zero replicas", "primary");
    action.onclick = async () => {
      if (!window.confirm("Confirm the destination application configuration and dependencies are ready. Restore the original replica count?")) return;
      action.disabled = true;
      try { await api("/api/start-workload", {id: active.id, signedOff: true}); await refresh(); }
      catch (err) { message(err.message); }
      finally { action.disabled = false; }
    };
    detail.append(action);
  }
}

async function refresh() {
  session = await api("/api/status");
  scanButton();
  showRuns();
}

byId("discover-tab").onclick = () => tab(true);
byId("runs-tab").onclick = () => { tab(false); refresh().catch(err => message(err.message)); };
async function poll() {
  try { await refresh(); }
  catch (err) { message(err.message); }
  finally { setTimeout(poll, 4000); }
}
loadConnections();
poll();
