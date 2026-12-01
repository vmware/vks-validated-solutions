"""Pair a vSphere Client tab with the operator's Supervisor and VKS sessions."""

import argparse
import getpass
import http.client
import json
import sys

from sso_probe.auth import OperatorSession, add_auth_arguments, origin, tls_context
from sso_probe.probe import choose_cluster, identity, principal
from console.kube import NAMESPACE, Problem


def pair(args, code):
    # Validate the administrator-supplied service origin before asking for a login.
    address = origin(args.plugin)
    trust = tls_context(args.plugin_ca)
    if not NAMESPACE.fullmatch(args.namespace) or not code.strip():
        raise ValueError("A hosting namespace and an active pairing code are required")
    session = OperatorSession(args)
    supervisor = session.supervisor_client()
    user = principal(identity(supervisor)["user"])
    if args.sso_user and user != principal(args.sso_user):
        raise ValueError("The Supervisor authenticated a different operator")
    _, cluster, endpoint = choose_cluster(supervisor, args.namespace, args.cluster)
    guest = session.guest_client(args.namespace, cluster, endpoint)
    if user != principal(identity(guest)["user"]):
        raise ValueError("The selected guest authenticated a different operator")

    # Share only the two API-scoped sessions. The service verifies the one-time
    # code, the browser identity, group membership and both destination APIs.
    conn = http.client.HTTPSConnection(*address, context=trust, timeout=40)
    try:
        body = {"code": code.strip(), "supervisorToken": supervisor.bearer_token(),
                "guestToken": guest.bearer_token()}
        conn.request("POST", "/api/pair/complete", json.dumps(body).encode(),
                     {"Content-Type": "application/json", "Accept": "application/json"})
        reply = conn.getresponse()
        if not 200 <= reply.status < 300:
            raise ValueError(f"Pairing was declined (HTTP {reply.status}). Check the open tab, route and operator.")
        if json.loads(reply.read(8192)).get("paired") is not True:
            raise ValueError("The service did not confirm pairing")
    finally:
        conn.close()
    print(f"Paired with {cluster} in {args.namespace}. Return to the vSphere Client.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_auth_arguments(parser)
    parser.add_argument("--plugin", required=True, help="Enrolled plug-in service HTTPS origin supplied by the administrator")
    parser.add_argument("--plugin-ca", help="Trusted PEM certificate bundle for the plug-in service")
    parser.add_argument("--namespace", required=True, help="Hosting vSphere Namespace")
    parser.add_argument("--cluster", required=True, help="VKS cluster selected in the plug-in")
    args = parser.parse_args(argv)
    try:
        pair(args, getpass.getpass("One-time code shown in your vSphere Client tab: "))
    except (ValueError, RuntimeError, OSError, EOFError, Problem, http.client.HTTPException) as exc:
        print(f"Pairing stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
