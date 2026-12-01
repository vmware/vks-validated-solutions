"""Loopback operator UI and a durable journal for the single migration worker."""

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import threading
from urllib.parse import parse_qsl, urlsplit
import uuid

from . import discovery, operations, workflow
from .connections import Connections
from .kube import Problem, UUID, write_json

STATIC = Path(__file__).parent / "static"


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def signature(inventory, workload):
    # Bind the browser selection to exactly what the operator saw, even if a
    # later scan finds a same-name Deployment or a different backing disk.
    reviewed = [inventory["route"], inventory["endpoints"], inventory["clusters"], inventory["snapshotClasses"], workload]
    return hashlib.sha256(json.dumps(reviewed, sort_keys=True).encode()).hexdigest()


class Worker:
    def __init__(self, connections, directory):
        self.connections = connections
        self.directory = directory.resolve()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.directory.stat().st_mode & 0o077:
            raise ValueError("Use a private state directory with mode 0700")
        self.file_lock = (self.directory/".worker.lock").open("a")
        fcntl.flock(self.file_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.mutex = threading.RLock()
        self.active = None
        for r in self.history():
            if r["state"] == "running":
                self.update(r, r["stage"], "review", "Worker restarted. Inspect the private evidence before recovery.")

    def path(self, run):
        if not isinstance(run, str) or not UUID.fullmatch(run):
            raise Problem("Invalid migration run ID")
        return self.directory/run/"run.json"

    def history(self):
        with self.mutex:
            result = [json.loads(p.read_text()) for p in self.directory.glob("*/run.json")]
            return sorted(result, key=lambda r: r["created"], reverse=True)

    def update(self, plan, stage, state="running", error=None):
        with self.mutex:
            plan.update(stage=stage, state=state, error=error)
            plan["events"].append({"time": now(), "stage": stage, "state": state})
            write_json(self.path(plan["id"]), plan)

    def scan(self, route, *, preview=False, connections=None):
        route, settings = (connections or self.connections).resolve(route)
        result = discovery.scan(settings, preview=preview)
        result.update(route=route, endpoints=settings.endpoints())
        return settings, result

    def inventory(self, route=None, *, connections=None):
        settings, result = self.scan(route, preview=True, connections=connections)
        # Keep an unavailable backup store visible without hiding the source
        # inventory. The write path repeats these checks before source downtime.
        result["notices"] = []
        for role in ("source", "destination"):
            try:
                operations.backup_location(getattr(settings, role), writable=role == "source")
            except Problem as exc:
                result["notices"].append(f"{role.capitalize()} Velero: {exc}")
        # Preview the route once per scan. At approval each selected volume
        # gets its own fresh checks with its real capacity and FCD identity.
        candidate = next((w for w in result["workloads"] if not w["blockers"]), None)
        if candidate and not result["routeBlockers"]:
            try:
                operations.preview_storage(settings, candidate, str(uuid.uuid4()))
            except Problem as exc:
                result["notices"].append(f"Supervisor admission for {candidate['name']}: {exc}")
        for workload in result["workloads"]:
            workload["review"] = None if result["routeBlockers"] else signature(result, workload)
        return result

    def start(self, data, *, connections=None, actor=None, on_finish=None):
        settings, inventory = self.scan(data.get("route"), connections=connections)
        w = next((w for w in inventory["workloads"] if w["name"] == data.get("workload")), None)
        if inventory["routeBlockers"] or not w or w["blockers"] or data.get("review") != signature(inventory, w):
            raise Problem("The selection is blocked or discovery changed. Scan again.")
        if data.get("protected") is not True:
            raise Problem("Confirm source protection and destination storage access before starting")
        verification = operations.verification_options(data)
        classes, chosen = inventory["snapshotClasses"], data.get("snapshotClass", "")
        if (classes and chosen not in classes) or (not classes and chosen):
            raise Problem("Choose a compatible source snapshot class")
        filesystem = data.get("filesystem") or w["filesystem"]
        if (not isinstance(filesystem, str) or not re.fullmatch(r"[A-Za-z0-9._+-]{1,64}", filesystem)
                or (w["filesystem"] and filesystem != w["filesystem"])):
            raise Problem("Confirm the actual filesystem when the source PV omits fsType")
        run = str(uuid.uuid4())
        plan = {"id": run, "created": now(), "workload": w, "clusters": inventory["clusters"],
                "route": inventory["route"], "endpoints": inventory["endpoints"],
                "snapshotClasses": classes, "snapshotClass": chosen, "filesystem": filesystem,
                "approvedFCD": w["fcd"], "approvedPVC": w["pvcUID"], "events": [], **verification}
        if actor is not None:
            plan["approvedBy"] = actor
        with self.mutex:
            self.available()
            for old in self.history():
                if old["approvedFCD"] == w["fcd"] and old["state"] != "complete" and old["stage"] != "Preflight":
                    raise Problem("This FCD already has a run requiring sign-off or recovery. Inspect its evidence.")
            self.path(run).parent.mkdir(mode=0o700)
            self.launch(settings, plan, "Preflight", workflow.migrate, on_finish)
        return {"id": run}

    def available(self):
        if self.active is not None:
            raise Problem("A migration operation is already in progress")

    def activate(self, run, data, *, connections=None, actor=None, on_finish=None):
        with self.mutex:
            self.available()
            path = self.path(run)
            if not path.exists():
                raise Problem("Unknown migration run")
            plan = json.loads(path.read_text())
            if plan["state"] != "ready" or data.get("signedOff") is not True:
                raise Problem("Only a verified run with application sign-off may start writers")
            route = plan.get("route")
            connections = connections or self.connections
            if route is None:
                # Journals from the single-route console predate profile keys.
                # Their verified handoff and recorded cluster UIDs identify the route.
                handoff = json.loads((path.parent/"handoff.json").read_text())
                route = connections.historical_route(handoff["spec"], plan["clusters"])
            _, settings = connections.resolve(route)
            if "endpoints" in plan and plan["endpoints"] != settings.endpoints():
                raise Problem("The saved connection settings have changed since this migration")
            if actor is not None:
                plan["signedOffBy"] = actor
            self.launch(settings, plan, "Starting destination", workflow.activate, on_finish)
        return {"id": run}

    def launch(self, settings, plan, first, operation, on_finish=None):
        self.update(plan, first)
        self.active = plan["id"]
        def execute():
            try:
                def record(stage, state="running"):
                    if stage != plan["stage"] or state != plan["state"]:
                        self.update(plan, stage, state)
                operation(settings, plan, self.path(plan["id"]).parent, record)
            except Exception as exc:
                self.update(plan, plan["stage"], "review", str(exc)[:650])
            finally:
                try:
                    if on_finish:
                        on_finish()
                finally:
                    with self.mutex:
                        self.active = None
        try:
            threading.Thread(target=execute, name="fcd-migration", daemon=False).start()
        except RuntimeError:
            # Nothing has executed. Release the worker while preserving the approved run.
            self.active = None
            self.update(plan, first, "review", "Could not start the worker thread.")
            raise


def serve(worker, port):
    token = secrets.token_urlsafe(32)
    class Handler(BaseHTTPRequestHandler):
        def reply(self, code, value, mime="application/json"):
            body = json.dumps(value).encode() if mime == "application/json" else value
            self.send_response(code)
            for key, val in {"Content-Type": mime, "Content-Length": str(len(body)), "Cache-Control": "no-store",
                             "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                             "Content-Security-Policy": "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"}.items():
                self.send_header(key, val)
            self.end_headers()
            self.wfile.write(body)

        def local(self):
            # Kubernetes port-forward may use a different client-side port. An
            # exact loopback hostname plus same-origin checks prevents DNS rebinding.
            return bool(re.fullmatch(r"(127\.0\.0\.1|localhost)(:[0-9]{1,5})?", self.headers.get("Host", "")))

        def do_GET(self):
            if not self.local():
                return self.reply(403, {"error": "Use the loopback address"})
            try:
                if self.path == "/api/status":
                    connections = worker.connections
                    status = {"token": token, "runs": worker.history(), "mode": connections.mode}
                    if connections.legacy:
                        source = connections.sources["source"]
                        target = connections.destinations["destination"]
                        status.update(source=source.namespace, sourceContext=source.context,
                                      target=target.vks.namespace, targetContext=target.vks.context,
                                      hosting=target.supervisor.namespace)
                    return self.reply(200, status)
                if self.path == "/api/connections":
                    return self.reply(200, worker.connections.choices())
                url = urlsplit(self.path)
                if url.path == "/api/discovery":
                    pairs = parse_qsl(url.query, strict_parsing=True, keep_blank_values=True, max_num_fields=4)
                    route = dict(pairs)
                    if len(route) != len(pairs):
                        raise Problem("Each route selection must appear only once")
                    return self.reply(200, worker.inventory(route if pairs else None))
                assets = {"/": "index.html", "/app.js": "app.js", "/style.css": "style.css"}
                if self.path not in assets:
                    return self.reply(404, {"error": "Unknown path"})
                asset = STATIC/assets[self.path]
                return self.reply(200, asset.read_bytes(), mimetypes.guess_type(asset)[0])
            except (Problem, OSError, ValueError, KeyError) as exc:
                self.reply(409, {"error": str(exc)[:650]})

        def do_POST(self):
            origin = self.headers.get("Origin", "")
            if (not self.local() or origin != "http://" + self.headers["Host"] or
                    not secrets.compare_digest(self.headers.get("X-Migration-Token", ""), token)):
                return self.reply(403, {"error": "Reopen the console on localhost to submit an operation"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if self.headers.get_content_type() != "application/json" or not 0 < length <= 8192:
                    return self.reply(400, {"error": "Expected a small JSON request"})
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Expected an object")
                if self.path == "/api/runs":
                    result = worker.start(data)
                elif self.path == "/api/start-workload":
                    result = worker.activate(data.get("id"), data)
                else:
                    return self.reply(404, {"error": "Unknown operation"})
                self.reply(202, result)
            except (Problem, OSError, KeyError, ValueError, TypeError) as exc:
                self.reply(409, {"error": str(exc)[:650]})
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Migration console at http://127.0.0.1:{server.server_port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--port", default=8765, type=int)
    args = parser.parse_args()
    os.umask(0o077)
    serve(Worker(Connections(json.loads(args.config.read_text())), args.state_dir), args.port)
