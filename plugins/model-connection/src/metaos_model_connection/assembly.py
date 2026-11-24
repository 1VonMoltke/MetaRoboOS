"""Derive a new RoboCasa Bundle without editing frozen source resources."""
import json
from pathlib import Path
import runpy

from metaos_runtime.process import atomic_json
from .cli import resource
from .config import fingerprint, load


def attach(config_path, python, template, composer, output):
    config = load(config_path)
    template, composer, output = (Path(p).absolute() for p in (template, composer, output))
    if output.exists() or any(p.is_symlink() for p in (output, *output.parents)):
        raise ValueError("Use a new ordinary assembly directory")
    local = runpy.run_path(str(composer))
    original = local["verify"](template)
    for node in original["components"].values():
        for item in node["paths"].values():
            if item["mode"] in {"tree", "python"} and output.is_relative_to(Path(item["path"])):
                raise ValueError("Assembly output overlaps frozen inputs")
    if output.is_relative_to(template):
        raise ValueError("Assembly output overlaps the template")
    app_alias, os_alias = original["application"], original["system"]
    app = original["components"][app_alias]
    context_alias = app["bindings"].get("context")
    context = original["components"].get(context_alias, {})
    if ("robocasa.context/v1" not in context.get("descriptor", {}).get("provides", [])
            or context["descriptor"].get("outputs", {}).get("config") != "{self.paths.source}/agent.json"
            or config["api_key_env"] != "OPENAI_API_KEY"
            or "OPENAI_API_KEY" not in app["descriptor"].get("env", [])):
        raise ValueError("Use a prepared RoboCasa Bundle with OPENAI_API_KEY")
    agent_path = Path(context["paths"]["source"]["path"]) / "agent.json"
    llm = json.loads(agent_path.read_text()).get("runtime", {}).get("llm", {})
    if llm.get("model") != config["model"] or llm.get("base_url", "").rstrip("/") != config["endpoint"]:
        raise ValueError("Connection must match the frozen native Agent model and endpoint")
    alias = "model_connection"
    if alias in original["components"] or any(alias in original["components"][a]["descriptor"].get("requires", {})
            for a in (app_alias, os_alias)):
        raise ValueError("Bundle already declares a model connection")
    output.mkdir(parents=True, mode=0o700)
    pool = output / "resources"
    pool.mkdir()
    resource(config_path, Path(python).absolute(), pool / alias)
    components = {alias: {"resource": alias}}
    for name, node in original["components"].items():
        desc = json.loads(json.dumps(node["descriptor"]))
        desc["paths"] = node["paths"]
        bindings = dict(node["bindings"])
        if name in (app_alias, os_alias):
            desc.setdefault("requires", {})[alias] = ("model.chat/v1" if name == app_alias else "metaos.model-connection/v1")
            bindings[alias] = alias
        directory = pool / name
        directory.mkdir()
        atomic_json(directory / "resource.json", desc)
        components[name] = {"resource": name, "bindings": bindings}
    spec = output / "local.json"
    atomic_json(spec, {"api": "metaos.local-harness/v1", "components": components})
    local["build"](spec, pool, output / "bundle")
    derived = local["verify"](output / "bundle")
    if (derived["system_plan"] != original["system_plan"] or any(
            derived["inputs"][name] != original["inputs"][name] for name in original["components"])):
        raise ValueError("Derived assembly changed original inputs")
    local["verify"](template)
    report = {"status": "prepared", "template_fingerprint": original["fingerprint"],
        "bundle": str(output / "bundle"), "bundle_fingerprint": derived["fingerprint"],
        "resources": str(pool), "spec": str(spec), "config_fingerprint": fingerprint(config),
        "model_contacted": False, "tunnel_started": False, "native_task_tested": False}
    atomic_json(output / "assembly.json", report)
    return report
