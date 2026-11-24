#!/usr/bin/env python3
"""Build a separate, identifiable RoboRSI wheel with bounded tool retries.

No existing environment or sibling checkout is modified. Exact-match guards
reject incompatible upstream sources. Runtime defaults remain unchanged (1).
"""

import argparse
import base64
import csv
import hashlib
import io
import json
from pathlib import Path
import zipfile


def replace_exact(text, old, new, count=1):
    if text.count(old) != count:
        raise ValueError(f"Incompatible upstream source: expected {count} occurrences of {old!r}")
    return text.replace(old, new)


def build(source, output):
    with zipfile.ZipFile(source) as wheel:
        files = {name: wheel.read(name) for name in wheel.namelist() if not name.endswith("/")}
    config_path = "roborsi/runtime/config.py"
    config = files[config_path].decode()
    config = replace_exact(config, "    output_retries: int = 1\n",
                           "    output_retries: int = 1\n    tool_retries: int = 1\n", 2)
    config = replace_exact(config, "    if type(config.output_retries) is not int",
                           '    if type(config.tool_retries) is not int or config.tool_retries < 0:\n'
                           '        raise ValueError("tool_retries must be a non-negative integer")\n'
                           "    if type(config.output_retries) is not int")
    config = replace_exact(config, '            "output_retries",\n',
                           '            "output_retries",\n            "tool_retries",\n')
    factory_path = "roborsi/runtime/factory.py"
    factory = files[factory_path].decode()
    factory = replace_exact(factory,
        '"output": config.output_retries if config else runtime.output_retries\n',
        '"output": config.output_retries if config else runtime.output_retries,\n'
        '                "tools": config.tool_retries if config else runtime.tool_retries,\n')
    factory = replace_exact(factory,
        'retries={"output": runtime.output_retries if runtime is not None else 1}',
        'retries={"output": runtime.output_retries if runtime is not None else 1,\n'
        '                     "tools": runtime.tool_retries if runtime is not None else 1}')
    for name in ("config", "runtime"):
        factory = replace_exact(factory, f'retries={{"output": {name}.output_retries}}',
                                f'retries={{"output": {name}.output_retries, "tools": {name}.tool_retries}}')
    files[config_path], files[factory_path] = config.encode(), factory.encode()
    old = "roborsi-0.1.0.dist-info"
    new = "roborsi-0.1.0+metaos.toolretry1.dist-info"
    metadata = files[old + "/METADATA"].decode()
    files[old + "/METADATA"] = replace_exact(metadata, "\nVersion: 0.1.0\n",
        "\nVersion: 0.1.0+metaos.toolretry1\n").encode()
    files = {name.replace(old + "/", new + "/"): data for name, data in files.items()
             if name != old + "/RECORD"}
    record = io.StringIO(newline="")
    writer = csv.writer(record, lineterminator="\n")
    for name, data in sorted(files.items()):
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        writer.writerow([name, "sha256=" + digest, len(data)])
    writer.writerow([new + "/RECORD", "", ""])
    files[new + "/RECORD"] = record.getvalue().encode()
    output.mkdir(parents=True, exist_ok=True)
    target = output / "roborsi-0.1.0+metaos.toolretry1-py3-none-any.whl"
    # Refuse to overwrite an existing wheel or installation artifact.
    with target.open("xb") as stream, zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as wheel:
        for name, data in sorted(files.items()):
            wheel.writestr(name, data)
    return {"source": str(source), "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "wheel": str(target), "wheel_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
            "version": "0.1.0+metaos.toolretry1", "default_tool_retries": 1}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(build(args.source, args.output), indent=2))
