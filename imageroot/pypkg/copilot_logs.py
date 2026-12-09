#
# Copyright (C) 2026 Genius Dynamics
# SPDX-License-Identifier: GPL-3.0-or-later
#

"""Optional shipping of this module's logs to a cluster collector.

Discovery follows the NS8 service contract (see the ns8-opensearch
AGENTS.md): Graylog and OpenSearch instances are found in Redis
(`cluster/module_uuid`, `cluster/module_node`, `node/<id>/vpn`), their
endpoints are read from the provider itself, never assumed:

- Graylog: `get-configuration` returns `ingestion_ports.gelf_tcp` (the
  reader role covers `get-*` actions).
- OpenSearch: the `srv/tcp/opensearch` record, and scoped writer
  credentials from its `register-consumer` action (the consumer role).

The saved choice lives in the module environment (no secret); the
OpenSearch password lives in state/logs.env (mode 0600, backed up).
Active upstream bindings are recorded in state/dependencies.json and in
this module's own Redis set `module/<id>/dependencies`, so push-sbom
style reporting in other modules can consume the same shape.
"""

import json
import os
import re
import sys

import agent

GRAYLOG_MODULES = re.compile(r"graylog[0-9]+")
UNITS = [
    "copilot-backend.service",
    "copilot-frontend.service",
    "copilot-prowler.service",
    "copilot-nuclei.service",
    "mysql-app.service",
    "rustfs-app.service",
]


def state(*parts):
    return os.path.join(os.environ["AGENT_STATE_DIR"], *parts)


def load():
    return {
        "enabled": os.environ.get("LOG_SHIPPING_ENABLED") == "true",
        "target": os.environ.get("LOG_TARGET_MODULE", ""),
        "target_type": os.environ.get("LOG_TARGET_TYPE", ""),
        "target_uuid": os.environ.get("LOG_TARGET_UUID", ""),
    }


def invalid(field, error):
    agent.set_status("validation-failed")
    json.dump([{"field": field, "parameter": field, "error": error}], sys.stdout)
    sys.exit(3)


def module_uuid(rdb, module_id):
    return rdb.hget("cluster/module_uuid", module_id) or ""


def vpn_address(rdb, module_id):
    node = rdb.hget("cluster/module_node", module_id) or ""
    if not node:
        return ""
    return rdb.hget(f"node/{node}/vpn", "ip_address") or ""


def targets():
    """The log collectors the administrator can choose from (no secrets)."""
    try:
        rdb = agent.redis_connect(use_replica=True)
    except Exception:
        return []
    result = []
    try:
        for record in agent.list_service_providers(rdb, "opensearch", "tcp"):
            module_id = record.get("module_id", "")
            if module_id and record.get("host") and record.get("port"):
                result.append({
                    "module_id": module_id,
                    "module_uuid": record.get("module_uuid", ""),
                    "service": "opensearch",
                    "label": record.get("ui_name") or module_id,
                })
        uuids = rdb.hgetall("cluster/module_uuid") or {}
        for module_id in sorted(uuids):
            if GRAYLOG_MODULES.fullmatch(module_id):
                result.append({
                    "module_id": module_id,
                    "module_uuid": uuids[module_id],
                    "service": "graylog",
                    "label": module_id,
                })
    except Exception as ex:
        print(agent.SD_WARNING + f"cannot discover the log collectors: {ex}", file=sys.stderr)
    return result


def resolve_graylog(module_id):
    """(vpn_ip, gelf_tcp_port) of a Graylog instance, from the provider."""
    rdb = agent.redis_connect(use_replica=True)
    address = vpn_address(rdb, module_id)
    if not address:
        return None
    try:
        response = agent.tasks.run(
            f"module/{module_id}", "get-configuration", data={},
            extra={"isNotificationHidden": True})
    except Exception as ex:
        print(agent.SD_WARNING + f"get-configuration of {module_id} failed: {ex}", file=sys.stderr)
        return None
    output = (response or {}).get("output") or {}
    ingestion = output.get("ingestion") or {}
    ports = output.get("ingestion_ports") or {}
    if response.get("exit_code") != 0 or not ingestion.get("gelf"):
        return None
    try:
        port = int(ports.get("gelf_tcp") or 0)
    except ValueError:
        port = 0
    return (address, port) if port else None


def resolve_opensearch(module_id):
    """The srv record of an OpenSearch instance, for register-consumer."""
    rdb = agent.redis_connect(use_replica=True)
    for record in agent.list_service_providers(rdb, "opensearch", "tcp"):
        if record.get("module_id") == module_id and record.get("host") and record.get("port"):
            return record
    return None


def obtain_opensearch_credentials(module_id):
    """Scoped writer credentials for the logs index prefix, if new ones are needed."""
    prefix = "ns8-logs-" + os.environ["MODULE_ID"]
    logs_path = state("logs.env")
    saved = {}
    if os.path.exists(logs_path):
        try:
            saved = agent.read_envfile(logs_path)
        except OSError:
            saved = {}
    if (saved.get("LOG_OPENSEARCH_MODULE_ID") == module_id
            and saved.get("LOG_OPENSEARCH_INDEX_PREFIX") == prefix
            and saved.get("LOG_PASSWORD")):
        return saved
    response = agent.tasks.run(
        f"module/{module_id}", "register-consumer",
        data={"index_prefix": prefix},
        extra={"isNotificationHidden": True})
    output = (response or {}).get("output") or {}
    if (response.get("exit_code") != 0 or not output.get("username")
            or not output.get("password") or not output.get("host")
            or not output.get("port")):
        return None
    credentials = {
        "LOG_OPENSEARCH_HOST": str(output["host"]),
        "LOG_OPENSEARCH_PORT": str(output["port"]),
        "LOG_USERNAME": output["username"],
        "LOG_PASSWORD": output["password"],
        "LOG_OPENSEARCH_INDEX_PREFIX": output.get("index_prefix") or prefix,
        "LOG_OPENSEARCH_MODULE_ID": module_id,
    }
    write_envfile(logs_path, credentials, 0o600)
    return credentials


def release_opensearch_credentials(module_id):
    """Drop the scoped credentials of an OpenSearch target (best effort)."""
    try:
        response = agent.tasks.run(
            f"module/{module_id}", "unregister-consumer", data={},
            extra={"isNotificationHidden": True})
        if (response or {}).get("exit_code") != 0:
            print(agent.SD_WARNING + f"cannot unregister the log consumer on {module_id}", file=sys.stderr)
    except Exception as ex:
        print(agent.SD_WARNING + f"cannot unregister the log consumer on {module_id}: {ex}", file=sys.stderr)
    for name in ("logs.env",):
        try:
            os.unlink(state(name))
        except OSError:
            pass


def write_envfile(path, values, mode=0o644):
    tmp = path + ".tmp"
    with open(tmp, "w") as fp:
        for key in sorted(values):
            fp.write(f"{key}={values[key]}\n")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def render_vector(kind, values):
    """Render state/vector.toml from the shipped template."""
    template_name = "vector-graylog.toml.template" if kind == "graylog" else "vector-opensearch.toml.template"
    install = os.environ["AGENT_INSTALL_DIR"]
    with open(os.path.join(install, "etc", template_name)) as fp:
        text = fp.read()
    replacements = {
        "__MODULE_ID__": os.environ["MODULE_ID"],
        "__NODE_ID__": os.environ.get("NODE_ID", ""),
        "__UNITS__": ", ".join(f'"{unit}"' for unit in UNITS),
        "__GRAYLOG_HOST__": values.get("host", ""),
        "__GRAYLOG_PORT__": str(values.get("port", "")),
        "__OPENSEARCH_HOST__": values.get("LOG_OPENSEARCH_HOST", ""),
        "__OPENSEARCH_PORT__": values.get("LOG_OPENSEARCH_PORT", ""),
        "__OPENSEARCH_INDEX__": values.get("LOG_OPENSEARCH_INDEX_PREFIX", "") + "-*",
    }
    for token, value in replacements.items():
        text = text.replace(token, value)
    tmp = state("vector.toml") + ".tmp"
    with open(tmp, "w") as fp:
        fp.write(text)
    os.replace(tmp, state("vector.toml"))


def record_dependencies(entries):
    """Persist the active upstream bindings (state/dependencies.json + Redis set)."""
    tmp = state("dependencies.json") + ".tmp"
    with open(tmp, "w") as fp:
        json.dump(entries, fp, indent=2)
        fp.write("\n")
    os.replace(tmp, state("dependencies.json"))
    try:
        rdb = agent.redis_connect(privileged=True)
        key = f"module/{os.environ['MODULE_ID']}/dependencies"
        pipe = rdb.pipeline()
        pipe.delete(key)
        for entry in entries:
            if entry.get("module_id"):
                pipe.sadd(key, entry["module_id"])
        pipe.execute()
    except Exception as ex:
        print(agent.SD_WARNING + f"cannot record the dependencies in Redis: {ex}", file=sys.stderr)
