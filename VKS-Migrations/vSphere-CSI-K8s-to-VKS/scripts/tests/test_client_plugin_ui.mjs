// Browser integration of the remote UI with a simulated vSphere frame and API.
// Run with Node 18+ and Google Chrome (set CHROME_BIN for another installation).
import assert from "node:assert/strict";
import {execFileSync, spawn} from "node:child_process";
import {once} from "node:events";
import {existsSync} from "node:fs";
import {mkdtemp, readFile, rm} from "node:fs/promises";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import {setTimeout as delay} from "node:timers/promises";

const chromePath = process.env.CHROME_BIN || ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  "/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser"].find(existsSync);
assert.ok(chromePath, "Set CHROME_BIN to an installed Chrome or Chromium binary");
const web = new URL("../../prototype/client_plugin/web/", import.meta.url);
const route = {id: "lab", supervisor: "https://supervisor.example", hostingNamespace: "hosting", cluster: "vks"};
const posts = [], errors = [], marker = "test-sdk-session";
const username = "LAB\\O'Connor";
const pluginURL = "https://pair.example:9443";
let pairing = {pluginURL, pluginCA: "~/lab certs/plugin's CA.pem", supervisorCA: "/etc/lab certs/supervisor.pem"};
let pairingCode = "TEST-CODE";
let paired = false, activated = false;

// Decode the displayed POSIX command the way the workstation shell would.
// Stand in for python3 so this test never opens a real pairing session.
function commandOptions(command) {
  const shell = 'python3() { printf "%s\\0" "$@"; }\n' + command;
  const args = execFileSync("/bin/sh", ["-c", shell], {encoding: "utf8"}).split("\0");
  assert.equal(args.pop(), "");
  assert.deepEqual(args.splice(0, 2), ["-m", "client_plugin.pair"]);
  const options = {};
  for (let i = 0; i < args.length; i += 2) {
    assert.ok(args[i].startsWith("--") && !Object.hasOwn(options, args[i]), args[i]);
    options[args[i]] = args[i + 1];
  }
  return options;
}

const fixture = http.createServer(async (req, res) => {
  function send(type, body) { res.writeHead(200, {"Content-Type": type}); res.end(body); }
  try {
    if (req.url === "/") {
      return send("text/html", '<iframe id="plugin" title="test" style="border:0;width:100%;height:100vh" src="/proxy/plugin/index.html"></iframe>');
    }
    if (req.url === "/api/ui/htmlClientSdk.js") {
      return send("text/javascript", `window.htmlClientSdk={initialize:cb=>cb(),app:{getTheme:()=>({name:"dark"}),getSessionInfo:cb=>cb({sessionToken:"${marker}"})}};`);
    }
    const resource = req.url.replace(/^\/proxy\/plugin\//, "");
    if (["index.html", "app.js", "migrations.js", "style.css", "plugin.json"].includes(resource)) {
      const types = {html: "text/html", js: "text/javascript", css: "text/css", json: "application/json"};
      return send(types[resource.split(".").pop()], await readFile(new URL(resource, web)));
    }
    if (!resource.startsWith("api/")) { res.writeHead(404); res.end(); return; }
    assert.equal(req.headers["x-vks-plugin-session"], marker);
    const method = resource.slice(4);
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const data = chunks.length ? JSON.parse(Buffer.concat(chunks).toString()) : {};
    if (method !== "session") posts.push({method, data});
    const cases = {
      session: {user: "sso:" + username, routes: [route], pairedRoute: paired ? "lab" : null, migrationEnabled: true, registrationEnabled: true},
      "pair/start": {code: pairingCode, expiresIn: 100, route, pairing},
      discover: {review: "storage-review", discovery: {guestNamespace: "apps", hostingNamespace: "hosting", supervisorPVCs: ["sup-pvc"],
        guestClaims: [{pvc: "orders-disk", supervisorPVC: "sup-pvc", fcd: "fixture-fcd"}]}},
      register: {registration: data.mode === "dry-run" ? {dryRun: "admitted"} : {pvc: "test-pvc", pv: "test-pv", fcd: "new-fcd"}},
      "migrations/choices": {sources: [{id: "source", preferred: "app", namespaces: [{name:"app", volumes:1}]}], namespaces:["apps"]},
      "migrations/scan": {workloads:[{name:"orders", claims:["orders-disk"], replicas:1, blockers:[], review:"migration-review", filesystem:"ext4"}],
        notices:[], routeBlockers:[], snapshotClasses:["retain"]},
      "migrations/start": {id:"run-1"},
      "migrations/runs": {runs:[{id:"run-1", workload:{name:"orders",replicas:1}, state:activated ? "complete" : "ready",
        stage:activated ? "Complete" : "Ready", approvedBy:"operator", signedOffBy:activated ? "reviewer" : null, events:[]}]},
      "migrations/activate": {},
      disconnect: {disconnected:true},
    };
    assert.ok(Object.hasOwn(cases, method), method);
    if (method === "migrations/activate") activated = true;
    if (method === "disconnect") paired = false;
    send("application/json", JSON.stringify(cases[method]));
  } catch (error) { errors.push(error.message); res.writeHead(500); res.end('{"error":"Fixture request failed"}'); }
});
const profile = await mkdtemp(path.join(os.tmpdir(), "vks-plugin-browser-"));
let chrome;
try {
  fixture.listen(0, "127.0.0.1");
  await once(fixture, "listening");
  chrome = spawn(chromePath, ["--headless=new", "--disable-gpu", "--disable-background-networking", "--no-first-run",
    "--no-default-browser-check", "--remote-debugging-pipe", "--user-data-dir=" + profile, "about:blank"],
    {stdio:["ignore", "ignore", "ignore", "pipe", "pipe"]});
  const pending = new Map();
  let serial = 0, input = "";
  chrome.stdio[4].on("data", chunk => {
    input += chunk.toString();
    let end;
    while ((end = input.indexOf("\0")) >= 0) {
      const item = JSON.parse(input.slice(0, end)); input = input.slice(end + 1);
      if (item.method === "Runtime.exceptionThrown") errors.push(item.params.exceptionDetails.exception?.description || "Browser exception");
      pending.get(item.id)?.(item);
    }
  });
  async function cdp(method, params = {}, sessionId) {
    const id = ++serial;
    const response = new Promise((resolve, reject) => {
      const timer = setTimeout(() => { pending.delete(id); reject(new Error("Timed out: " + method)); }, 15000);
      pending.set(id, item => { clearTimeout(timer); pending.delete(id); item.error ? reject(new Error(item.error.message)) : resolve(item.result); });
    });
    chrome.stdio[3].write(JSON.stringify({id, method, params, sessionId}) + "\0");
    return response;
  }
  const {targetId} = await cdp("Target.createTarget", {url:"about:blank"});
  const {sessionId} = await cdp("Target.attachToTarget", {targetId, flatten:true});
  await cdp("Runtime.enable", {}, sessionId);
  await cdp("Page.navigate", {url:"http://127.0.0.1:" + fixture.address().port}, sessionId);
  async function ui(expression) {
    const functionBody = `const d=document.querySelector("iframe")?.contentDocument;const id=s=>d?.getElementById(s);`;
    const out = await cdp("Runtime.evaluate", {expression:`(()=>{${functionBody}return ${expression}})()`,returnByValue:true}, sessionId);
    if (out.exceptionDetails) throw new Error(out.exceptionDetails.exception?.description || "Evaluation failed");
    return out.result.value;
  }
  const UNSAFE_JS_CHAR_MAP = {
    "<": "\\u003C",
    ">": "\\u003E",
    "/": "\\u002F",
    "\\": "\\\\",
    "\b": "\\b",
    "\f": "\\f",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
    "\0": "\\0",
    "\u2028": "\\u2028",
    "\u2029": "\\u2029"
  };
  const escapeUnsafeChars = value => value.replace(/[<>\/\\\b\f\n\r\t\0\u2028\u2029]/g, ch => UNSAFE_JS_CHAR_MAP[ch]);
  const safeJsStringLiteral = value => escapeUnsafeChars(JSON.stringify(value));
  async function wait(expression) {
    const end = Date.now()+12000;
    while (Date.now()<end) { if (await ui(expression)) return; await delay(50); }
    throw new Error("Timed out waiting for " + expression + " · " + await ui(`id("error")?.textContent`));
  }
  const click = id => ui(`id(${safeJsStringLiteral(id)}).click()`);
  const submit = id => ui(`id(${safeJsStringLiteral(id)}).requestSubmit()`);
  await wait(`id("connection") && !id("connection").hidden`);
  assert.equal(await ui(`d.documentElement.dataset.theme`), "dark");
  await cdp("Emulation.setDeviceMetricsOverride", {width:390,height:800,deviceScaleFactor:1,mobile:false}, sessionId);
  assert.equal(await ui(`d.body.textContent.includes("${marker}")`), false);
  assert.ok(await ui(`id("tools").hidden`));
  await click("pair");
  await wait(`id("pair-code").textContent==="TEST-CODE"`);
  const command = await ui(`id("pair-command").textContent`);
  assert.ok(!command.includes("$PLUGIN_URL") && !command.includes(pairingCode));
  assert.ok(command.includes('"$HOME"'), "Home-relative CA paths expand on the operator workstation");
  const expectedOptions = {"--plugin": pluginURL, "--supervisor": route.supervisor,
    "--namespace": route.hostingNamespace, "--cluster": route.cluster, "--sso-user": username};
  assert.deepEqual(commandOptions(command), {...expectedOptions,
    "--plugin-ca": path.join(process.env.HOME, "lab certs/plugin's CA.pem"),
    "--supervisor-ca": pairing.supervisorCA});
  paired = true;
  await wait(`!id("tools").hidden`);
  assert.ok(await ui(`d.documentElement.scrollWidth <= d.documentElement.clientWidth`), "Workspace fits narrow iframe");
  await cdp("Emulation.setDeviceMetricsOverride", {width:1360,height:840,deviceScaleFactor:1,mobile:false}, sessionId);
  await submit("discover");
  await wait(`id("claims").textContent.includes("fixture-fcd")`);
  await click("dry-run");
  await wait(`id("registration-result").textContent.includes("admitted")`);
  await click("prepare-disk");
  await submit("register");
  assert.equal(posts.filter(p => p.method === "register").length, 1);
  await ui(`id("register").querySelector("input").click()`);
  await submit("register");
  await wait(`id("registration-result").textContent.includes("new-fcd")`);
  await click("migration-tab");
  await wait(`id("source-ns").value==="app" && !id("workspace").disabled`);
  await submit("scan");
  await wait(`!id("approve").hidden && !id("workspace").disabled`);
  await ui(`(id("verification").value="sample",id("verification").dispatchEvent(new Event("change")))`);
  assert.ok(await ui(`id("file").disabled`));
  await submit("approve");
  assert.equal(posts.some(p => p.method === "migrations/start"), false);
  await click("protected");
  await submit("approve");
  await wait(`id("runs").querySelector("form") && !id("workspace").disabled`);
  assert.deepEqual(posts.find(p => p.method === "migrations/start").data, {
    route:"lab", source:"source", sourceNamespace:"app", namespace:"apps", workload:"orders", review:"migration-review",
    protected:true, snapshotClass:"retain", filesystem:"", verification:"sample",
  });
  await ui(`(id("runs").querySelector("input").click(), id("runs").querySelector("form").requestSubmit())`);
  await wait(`id("runs").textContent.includes("Complete") && !id("workspace").disabled`);
  assert.ok(await ui(`id("runs").textContent.includes("Signed off by reviewer")`));
  await click("disconnect");
  await wait(`id("tools").hidden`);
  pairing = {pluginURL};
  pairingCode = "SYSTEM-TRUST";
  await click("pair");
  await wait(`id("pair-code").textContent==="SYSTEM-TRUST"`);
  assert.deepEqual(commandOptions(await ui(`id("pair-command").textContent`)), expectedOptions);

  pairing = undefined;
  pairingCode = "LEGACY";
  await click("pair");
  await wait(`id("pair-code").textContent==="LEGACY"`);
  assert.ok(await ui(`id("pair-command").hidden && !id("pair-command").textContent`));
  assert.match(await ui(`id("pair-instructions").innerText`), /helper/i);
  assert.deepEqual(errors, []);
  console.log("Passed remote SDK bootstrap, pairing, scoped discovery, confirmed registration, reviewed migration, sign-off and disconnect.");
} finally {
  if (chrome && chrome.exitCode === null && chrome.signalCode === null) {
    const exited = once(chrome, "exit"); chrome.kill(); await exited;
  }
  fixture.closeAllConnections();
  fixture.close();
  await rm(profile, {recursive:true,force:true,maxRetries:3,retryDelay:100});
}
