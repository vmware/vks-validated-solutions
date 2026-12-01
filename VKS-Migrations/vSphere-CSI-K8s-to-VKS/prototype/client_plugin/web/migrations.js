// This view calls the same guarded cutover and activation workflow as the
// console. The route and the review returned for a Deployment travel together.
export function migrationViews({el, api, action, selectedRoute, showTab}) {
  let choices, inventory, reviewedRoute;

  function node(tag, text) {
    const item = document.createElement(tag);
    item.textContent = text;
    return item;
  }

  function resetPlan() {
    inventory = reviewedRoute = undefined;
    el("plan").hidden = el("approve").hidden = el("scan-notices").hidden = true;
    el("approve").reset();
    el("workload").replaceChildren();
  }

  function clear() {
    resetPlan();
    choices = undefined;
    for (const id of ["source", "source-ns", "target-ns", "runs"]) el(id).replaceChildren();
  }

  function fillSource() {
    resetPlan();
    const source = choices?.sources.find(item => item.id === el("source").value);
    const namespaces = source?.namespaces || [];
    el("source-ns").replaceChildren(...namespaces.map(ns => new Option(`${ns.name} (${ns.volumes} disks)`, ns.name)));
    if (namespaces.some(ns => ns.name === source?.preferred)) el("source-ns").value = source.preferred;
    const notices = [...(choices?.notices || []), ...(source?.notices || [])];
    el("scan-notices").textContent = notices.join(" ");
    el("scan-notices").hidden = !notices.length;
  }

  function currentRoute() {
    return {route: selectedRoute().id, source: el("source").value,
      sourceNamespace: el("source-ns").value, namespace: el("target-ns").value};
  }

  el("migration-tab").onclick = () => action("Loading source clusters and VKS namespaces…", async () => {
    showTab("migration");
    clear();
    choices = await api("migrations/choices", {route: selectedRoute().id});
    el("source").replaceChildren(...choices.sources.map(s => new Option(s.label || s.id, s.id)));
    el("target-ns").replaceChildren(...choices.namespaces.map(ns => new Option(ns, ns)));
    fillSource();
    if (!choices.sources.length || !choices.namespaces.length) return "No source and destination namespace pair is available.";
  });
  el("source").onchange = fillSource;
  el("source-ns").onchange = el("target-ns").onchange = resetPlan;

  function verificationFields() {
    const file = el("verification").value === "file";
    el("sample-hint").hidden = el("verification").value !== "sample";
    el("file-fields").hidden = !file;
    el("file").disabled = el("checksum").disabled = !file;
    el("file").required = file;
  }
  el("verification").onchange = verificationFields;

  function selectWorkload() {
    el("approve").reset();
    verificationFields();
    const workload = inventory?.workloads.find(w => w.name === el("workload").value);
    const blockers = workload?.blockers || [];
    el("blockers").replaceChildren(...blockers.map(reason => node("li", reason)));
    el("approve").hidden = !workload?.review || blockers.length > 0 || inventory.routeBlockers.length > 0;
    el("workload-detail").textContent = workload ? [
      `${workload.replicas} source replicas`, workload.claims.join(", "), workload.capacity,
      workload.filesystem, workload.storageClass,
    ].filter(Boolean).join(" · ") : "No Deployments were found in this namespace.";
    el("fs-label").hidden = Boolean(workload?.filesystem);
    el("filesystem").disabled = Boolean(workload?.filesystem);
    el("filesystem").required = !workload?.filesystem;
    const classes = inventory.snapshotClasses;
    el("snapshot").replaceChildren(...(classes.length ? classes.map(s => new Option(s, s)) :
      [new Option("No compatible snapshot class", "")]));
  }
  el("workload").onchange = selectWorkload;

  el("scan").onsubmit = event => {
    event.preventDefault();
    action("Scanning source workloads and destination access…", async () => {
      resetPlan();
      const route = currentRoute();
      inventory = await api("migrations/scan", route);
      reviewedRoute = route;
      const notices = [...inventory.routeBlockers, ...inventory.notices];
      el("scan-notices").textContent = notices.join(" ");
      el("scan-notices").hidden = !notices.length;
      el("workload").replaceChildren(...inventory.workloads.map(w => new Option(w.name, w.name)));
      const candidate = inventory.workloads.find(w => !w.blockers.length && w.review);
      if (candidate) el("workload").value = candidate.name;
      el("plan").hidden = false;
      selectWorkload();
      return "Source scan complete.";
    });
  };

  async function loadRuns() {
    const {runs} = await api("migrations/runs", {route: selectedRoute().id});
    const list = el("runs");
    list.replaceChildren();
    if (!runs.length) { list.append(node("p", "No migration runs for this route.")); return; }
    for (const run of runs) {
      const article = document.createElement("article");
      article.append(node("h3", run.workload.name + " · " + run.stage), node("p", [
        run.id, run.approvedBy && "Approved by " + run.approvedBy, run.signedOffBy && "Signed off by " + run.signedOffBy,
      ].filter(Boolean).join(" · ")));
      if (run.error) article.append(node("p", run.error));
      const events = document.createElement("details");
      events.append(node("summary", "Run details"));
      for (const step of run.events || []) events.append(node("p", step.stage + " · " + new Date(step.time).toLocaleString()));
      for (const [label, digest] of [["Source", run.sourceSHA256 || run.sourceSample?.sha256],
        ["Destination", run.destinationSHA256 || run.destinationSample?.sha256]]) {
        if (digest) events.append(node("p", label + " SHA-256 · " + digest));
      }
      article.append(events);
      if (run.state === "ready") {
        const form = document.createElement("form");
        form.className = "confirm";
        const label = node("label", "");
        label.className = "check";
        const check = document.createElement("input");
        check.type = "checkbox"; check.required = true;
        label.append(check, "I have verified the destination workload configuration and dependencies.");
        const button = node("button", run.workload.replicas === 0 ? "Sign off at zero replicas" : "Start destination workload");
        button.className = "primary"; button.type = "submit";
        form.append(label, button);
        form.onsubmit = event => {
          event.preventDefault();
          action("Submitting destination sign-off…", async () => {
            form.hidden = true;
            try {
              await api("migrations/activate", {route: selectedRoute().id, id: run.id, confirmed: check.checked});
            } catch (error) {
              throw new Error(error.message + " Refresh runs to check the destination state before signing off again.");
            }
            await loadRuns();
            return "Destination sign-off submitted.";
          });
        };
        article.append(form);
      }
      list.append(article);
    }
  }
  el("runs-tab").onclick = el("refresh-runs").onclick = () => action("Loading migration runs…", async () => {
    showTab("runs");
    await loadRuns();
  });

  el("approve").onsubmit = event => {
    event.preventDefault();
    action("Submitting the reviewed migration…", async () => {
      const chosen = inventory?.workloads.find(w => w.name === el("workload").value);
      if (!chosen?.review || !reviewedRoute || !el("protected").checked)
        throw new Error("Scan and review a protected source workload first.");
      const data = {...reviewedRoute, workload: chosen.name, review: chosen.review,
        protected: true, snapshotClass: el("snapshot").value, filesystem: el("filesystem").value,
        verification: el("verification").value};
      if (data.verification === "file") {
        data.file = el("file").value;
        data.expectedSHA256 = el("checksum").value;
      }
      // Discard the local approval even if the response is lost. The run can
      // then be recovered through history instead of resubmitting the request.
      resetPlan();
      let run;
      try {
        run = await api("migrations/start", data);
      } catch (error) {
        throw new Error(error.message + " Check Migration runs before approving another cutover.");
      }
      showTab("runs");
      await loadRuns();
      return `Migration ${run.id} submitted.`;
    });
  };
  return {clear};
}
