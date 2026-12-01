"""Verify the hosted manifest and register the remote extension on its enrolled vCenter."""

import argparse
from datetime import datetime, timezone
import getpass
import http.client
import json
from pathlib import Path
import ssl
import sys
from urllib.parse import quote, urlsplit

from .vcenter import APIError, VCenter
from sso_probe.auth import origin, tls_context


KEY = "org.vksmigrations.fcd"
VERSION = "0.1.1"
NAME = "VKS Migrations"
MANIFEST = Path(__file__).with_name("web") / "plugin.json"


def manifest_certificate(url, ca):
    endpoint = urlsplit(url)
    if endpoint.path != "/plugin.json" or endpoint.query or endpoint.fragment:
        raise ValueError("Use the HTTPS service URL ending in /plugin.json")
    host, port = origin(endpoint.scheme + "://" + endpoint.netloc)
    connection = http.client.HTTPSConnection(host, port, context=tls_context(ca), timeout=12)
    try:
        connection.connect()
        certificate = ssl.DER_cert_to_PEM_cert(connection.sock.getpeercert(binary_form=True))
        connection.request("GET", endpoint.path, headers={"Accept": "application/json"})
        response = connection.getresponse()
        body = response.read(256 * 1024 + 1)
        if response.status != 200 or len(body) > 256 * 1024:
            raise ValueError(f"Unable to verify plug-in manifest (HTTP {response.status})")
        # A stale image or an unrelated HTTPS service must not own our registration.
        if json.loads(body) != json.loads(MANIFEST.read_text()):
            raise ValueError("Published manifest differs from this plug-in release")
        return certificate
    finally:
        connection.close()


def extension(url, certificate, contact):
    description = {"_typeName": "Description", "label": NAME, "summary": "Migrate vSphere CSI workloads to VKS"}
    common = {"url": url, "company": NAME, "description": description}
    return {
        "_typeName": "Extension", "key": KEY, "company": NAME, "version": VERSION,
        "description": description, "lastHeartbeatTime": datetime.now(timezone.utc).isoformat(),
        "server": [{"_typeName": "ExtensionServerInfo", **common, "type": "MANIFEST_SERVER",
                    "serverCertificate": certificate, "adminEmail": [contact]}],
        "client": [{"_typeName": "ExtensionClientInfo", **common, "type": "vsphere-client-remote",
                    "version": VERSION}],
    }


def register(vc, user, password, record):
    content, _ = vc.call("GET", vc.vim + "/ServiceInstance/ServiceInstance/content")
    if content["about"]["instanceUuid"].casefold() != vc.guid.casefold():
        raise ValueError("vCenter GUID differs from the enrolled instance")
    session = vc.vim + "/SessionManager/" + quote(content["sessionManager"]["value"], safe="")
    manager = vc.vim + "/ExtensionManager/" + quote(content["extensionManager"]["value"], safe="")
    _, credential = vc.call("POST", session + "/Login", body={"userName": user, "password": password})
    if not credential:
        raise ValueError("vCenter did not return a registration session")
    headers = {"vmware-api-session-id": credential}
    try:
        previous, _ = vc.call("POST", manager + "/FindExtension", headers, {"extensionKey": KEY})
        if previous:
            raise ValueError(f"{KEY} is already registered. Inspect its version and URL in Client Plugins.")
        vc.call("POST", manager + "/RegisterExtension", headers, {"extension": record})
    finally:
        vc.call("POST", session + "/Logout", headers, {})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest-url", required=True, help="Public HTTPS URL served by the Supervisor Service")
    parser.add_argument("--manifest-ca", help="Trusted PEM CA bundle for the plug-in HTTPS endpoint")
    parser.add_argument("--contact", required=True, help="Administrator contact email for the extension record")
    parser.add_argument("--apply", action="store_true", help="Register in vCenter; the default prints the verified record")
    parser.add_argument("--config", type=Path, help="Copy of the service's plugin.json configuration")
    parser.add_argument("--vcenter-ca", help="Workstation path overriding the configured vCenter CA bundle")
    parser.add_argument("--user", help="vCenter registration user with Extension.Register; password is prompted")
    args = parser.parse_args(argv)
    if args.apply and (not args.config or not args.user):
        parser.error("--apply requires --config and --user")
    try:
        record = extension(args.manifest_url, manifest_certificate(args.manifest_url, args.manifest_ca), args.contact)
        if not args.apply:
            print(json.dumps(record, indent=2))
            return 0
        settings = json.loads(args.config.read_text())
        if args.vcenter_ca:
            settings["vcenterCA"] = args.vcenter_ca
        register(VCenter(settings), args.user, getpass.getpass("vCenter registration password: "), record)
        print(f"Registered {KEY} {VERSION}. Check Administration → Solutions → Client Plugins for deployment status.")
    except (ValueError, KeyError, OSError, RuntimeError, APIError, http.client.HTTPException) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
