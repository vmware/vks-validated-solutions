import {migrationViews} from "./migrations.js";

const el = id => document.getElementById(id);
let pluginSession, session, review;
let busy = false, pairingTimer, pairingDeadline;

function message(id, text = "") {
  el(id).textContent = text;
  el(id).hidden = !text;
}

function selectedRoute() {
  return session?.routes.find(route => route.id === el("route").value);
}

async function api(path, body) {
  // Keep the PSID in this frame, on the plug-in's own reverse-proxied origin.
  const options = {method: body === undefined ? "GET" : "POST", cache: "no-store",
    credentials: "same-origin", redirect: "error", headers: {"X-VKS-Plugin-Session": pluginSession}};
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(new URL("api/" + path, document.baseURI), options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `Request failed (HTTP ${response.status}).`);
  return data;
}

// Keep selectors and approvals together while a request is in flight. Changing
// a route or namespace later explicitly discards its reviewed operation.
async function action(progress, callback) {
  if (busy) return;
  busy = true;
  el("workspace").disabled = true;
  message("error");
  message("status", progress);
  try {
    const result = await callback();
    message("status", result || "");
  } catch (error) {
    message("status");
    message("error", error.message);
  } finally {
    busy = false;
    el("workspace").disabled = !pluginSession || !session;
  }
}

function clearStorage() {
  review = null;
  el("inventory").hidden = true;
  el("register").reset();
  el("register").hidden = true;
  el("prepare-disk").disabled = el("dry-run").disabled = false;
  message("registration-result");
}

const migrations = migrationViews({el, api, action, selectedRoute, showTab});

function showTab(name) {
  for (const id of ["storage", "migration", "runs"]) {
    el(id + "-panel").hidden = id !== name;
    if (id === name) el(id + "-tab").setAttribute("aria-current", "page");
    else el(id + "-tab").removeAttribute("aria-current");
  }
}

function endPairing() {
  clearInterval(pairingTimer);
  pairingTimer = undefined;
  el("pair-instructions").hidden = true;
  el("pair-code").textContent = "";
  el("pair-command").textContent = "";
}

function renderRoute() {
  endPairing();
  clearStorage();
  migrations.clear();
  showTab("storage");
  const route = selectedRoute();
  const paired = Boolean(route && session.pairedRoute === route.id);
  el("hosting").textContent = route?.hostingNamespace || "—";
  el("cluster").textContent = route?.cluster || "—";
  el("pair").hidden = !route || paired;
  el("disconnect").hidden = !session.pairedRoute;
  el("tools").hidden = !paired;
  const canMigrate = Boolean(session.migrationEnabled && paired);
  el("migration-tab").hidden = el("runs-tab").hidden = !canMigrate;
  el("prepare-disk").hidden = !(route?.registrationEnabled ?? session.registrationEnabled);
  message("status", !route ? "No destination routes are configured." :
    paired ? "Kubernetes access connected." : "Connect your Kubernetes access for this route.");
}

async function pollPairing() {
  if (busy || !pairingTimer) return;
  if (Date.now() >= pairingDeadline) {
    endPairing();
    message("status", "The code expired. Request a new code to connect.");
    return;
  }
  const timerAtStart = pairingTimer;
  try {
    const latest = await api("session");
    if (pairingTimer !== timerAtStart || busy) return;
    session = latest;
    if (session.pairedRoute === selectedRoute()?.id) renderRoute();
  } catch (error) {
    if (pairingTimer === timerAtStart) { endPairing(); message("error", error.message); }
  }
}

function shellQuote(value) {
  return "'" + value.replaceAll("'", "'\\''") + "'";
}

function workstationPath(path) {
  // Only the leading ~/ expands. Spaces, quotes and dollar signs in the filename stay literal.
  return path.startsWith("~/") ? '"$HOME"/' + shellQuote(path.slice(2)) : shellQuote(path);
}

function pairingCommand(pairing, route, user) {
  const command = ["python3 -m client_plugin.pair", "--plugin", shellQuote(pairing.pluginURL),
    "--supervisor", shellQuote(route.supervisor), "--namespace", shellQuote(route.hostingNamespace),
    "--cluster", shellQuote(route.cluster), "--sso-user", shellQuote(user.replace(/^sso:/i, ""))];
  if (pairing.pluginCA) command.push("--plugin-ca", workstationPath(pairing.pluginCA));
  if (pairing.supervisorCA) command.push("--supervisor-ca", workstationPath(pairing.supervisorCA));
  return command.join(" ");
}

el("pair").onclick = () => action("Requesting a pairing code…", async () => {
  endPairing();
  const result = await api("pair/start", {route: selectedRoute().id});
  if (result.pairing?.pluginURL) {
    message("pair-help", "Run this command from vSphere-CSI-K8s-to-VKS/prototype on your workstation. Enter the code and your SSO password when prompted.");
    message("pair-command", pairingCommand(result.pairing, result.route, session.user));
  } else {
    message("pair-help", "Run the pairing helper supplied by your administrator. Enter the code and your SSO password when prompted.");
    message("pair-command");
  }
  el("pair-code").textContent = result.code;
  el("pair-expiry").textContent = ` · expires in ${Math.ceil(result.expiresIn / 60)} min`;
  el("pair-instructions").hidden = false;
  pairingDeadline = Date.now() + result.expiresIn * 1000;
  pairingTimer = setInterval(pollPairing, 3000);
  return "Waiting for workstation pairing…";
});
el("disconnect").onclick = () => action("Disconnecting…", async () => {
  await api("disconnect", {});
  session = await api("session");
  renderRoute();
  return "Kubernetes access disconnected.";
});
el("route").onchange = renderRoute;
el("storage-tab").onclick = () => showTab("storage");
el("storage-namespace").oninput = clearStorage;

el("discover").onsubmit = event => {
  event.preventDefault();
  action("Discovering storage…", async () => {
    clearStorage();
    const answer = await api("discover", {route: selectedRoute().id, namespace: el("storage-namespace").value.trim()});
    const inventory = answer.discovery;
    const rows = inventory.guestClaims.map(claim => {
      const tr = document.createElement("tr");
      for (const value of [claim.pvc, claim.supervisorPVC || "—", claim.fcd || claim.unresolved || claim.phase || "—"]) {
        const td = document.createElement("td");
        td.textContent = value;
        tr.append(td);
      }
      return tr;
    });
    el("claims").replaceChildren(...rows);
    el("claim-count").textContent = `${rows.length} VKS claims in ${inventory.guestNamespace}. ${inventory.supervisorPVCs.length} Supervisor claims in ${inventory.hostingNamespace}.`;
    review = answer.review;
    el("inventory").hidden = false;
    return "Destination storage discovery complete.";
  });
};

async function register(mode) {
  if (!review) throw new Error("Discover storage for the selected route first.");
  const reviewed = review;
  if (mode === "register") {
    // A lost response can follow a persisted request. Never reopen the same
    // approval automatically. A fresh discovery is required after submission.
    review = null;
    el("register").hidden = true;
    el("register").reset();
    el("prepare-disk").disabled = el("dry-run").disabled = true;
  }
  let registration;
  try {
    ({registration} = await api("register", {review: reviewed, mode}));
  } catch (error) {
    if (mode === "register") {
      throw new Error(error.message + " Check the service's registration evidence before running another test.");
    }
    throw error;
  }
  const summary = mode === "dry-run" ? "The Supervisor admitted the server dry-run." :
    `Registered FCD ${registration.fcd}. Bound Supervisor PVC ${registration.pvc} to PV ${registration.pv}.`;
  message("registration-result", summary);
}
el("dry-run").onclick = () => action("Checking admission…", () => register("dry-run"));
el("prepare-disk").onclick = () => { el("register").reset(); el("register").hidden = false; };
el("cancel-disk").onclick = () => { el("register").hidden = true; el("register").reset(); };
el("register").onsubmit = event => {
  event.preventDefault();
  action("Registering the new test disk…", () => register("register"));
};

function sdkSession() {
  return new Promise((resolve, reject) => {
    const sdk = window.htmlClientSdk;
    if (!sdk || window.top === window) {
      reject(new Error("Open VKS Migrations from the registered vSphere Client plug-in."));
      return;
    }
    const timeout = setTimeout(() => reject(new Error("The vSphere Client session timed out. Reopen the plug-in.")), 15000);
    sdk.initialize(() => {
      try {
        const applyTheme = theme => {
          document.documentElement.dataset.theme = theme?.name === "dark" ? "dark" : "light";
        };
        applyTheme(sdk.app.getTheme?.());
        sdk.event?.onThemeChanged?.(applyTheme);
        sdk.app.getSessionInfo(info => {
          clearTimeout(timeout);
          if (typeof info?.sessionToken === "string" && info.sessionToken) resolve(info.sessionToken);
          else reject(new Error("The vSphere Client did not provide a plug-in session. Reopen the plug-in."));
        });
      } catch {
        clearTimeout(timeout);
        reject(new Error("Could not read the vSphere Client session. Reopen the plug-in."));
      }
    });
  });
}

async function boot() {
  try {
    pluginSession = await sdkSession();
    session = await api("session");
    el("operator").textContent = session.user;
    el("route").replaceChildren(...session.routes.map(route => new Option(route.id, route.id)));
    if (session.pairedRoute) el("route").value = session.pairedRoute;
    el("connection").hidden = false;
    el("workspace").disabled = false;
    renderRoute();
  } catch (error) {
    message("status");
    message("error", error.message);
  }
}
window.addEventListener("pagehide", endPairing);
boot();
