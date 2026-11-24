"""Small statvfs/fsync/usage probes, executed in an independently owned child."""
import os
from pathlib import Path
import stat
import tempfile
import time


class SampleFailure(ValueError):
    def __init__(self,code):
        super().__init__(code)
        self.code = code


def ordinary(path):
    path = Path(path).absolute()
    if any(p.is_symlink() for p in (path,*path.parents)) or not path.is_dir():
        raise ValueError("Use an existing ordinary storage directory")
    return path


def volume(role,path,io_directory):
    path, io_directory = ordinary(path), ordinary(io_directory)
    device = path.stat().st_dev
    if io_directory.stat().st_dev != device:
        raise SampleFailure('storage_probe_filesystem_mismatch')
    capacity = os.statvfs(path)
    started = time.monotonic()
    # Four KiB, a unique private file, fsync and unlink; no existing file edits.
    fd, name = tempfile.mkstemp(prefix=".metaos-io-",dir=io_directory)
    try:
        if os.write(fd,b'\0' * 4096) != 4096:
            raise OSError("Probe write incomplete")
        os.fsync(fd)
    finally:
        os.close(fd)
        Path(name).unlink(missing_ok=True)
    return {"role":role,"path":str(path),"io_directory":str(io_directory),"device":device,
        "total_bytes":capacity.f_blocks * capacity.f_frsize,"free_bytes":capacity.f_bavail * capacity.f_frsize,
        "total_inodes":capacity.f_files,"free_inodes":capacity.f_favail if capacity.f_files else None,
        "io_latency_s":time.monotonic()-started}


def usage(root,max_entries):
    count, size, largest_log = 0,0,0
    pending = [ordinary(root)]
    device = pending[0].stat().st_dev
    while pending:
        directory = pending.pop()
        try:
            stream = os.scandir(directory)
        except FileNotFoundError:
            continue
        with stream:
            for entry in stream:
                count += 1
                if count > max_entries:
                    raise ValueError("Storage scan entry limit exceeded")
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(info.st_mode) or info.st_dev != device:
                    raise ValueError("Linked or cross-filesystem output entry")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(entry.path))
                elif stat.S_ISREG(info.st_mode):
                    size += info.st_size
                    if entry.name.endswith((".log",".jsonl")):
                        largest_log = max(largest_log,info.st_size)
                else:
                    # Manager Unix sockets are ordinary live runtime metadata;
                    # they consume inodes, but do not contribute file bytes.
                    if not stat.S_ISSOCK(info.st_mode):
                        raise ValueError("Unexpected output file type")
    return {"entries":count,"bytes":size,"largest_log_bytes":largest_log}


def sample(request):
    root = ordinary(request["root"])
    rows = [volume("output",root,root)]
    if request.get("docker_root"):
        rows.append(volume("docker",request["docker_root"],request["docker_probe_directory"]))
    return {"api":"metaos.storage-sample/v1","time_ns":time.time_ns(),"volumes":rows,
        "usage":usage(root,request["max_scan_entries"])}


def evaluate(result,policy,*,admitted=False):
    reasons, warnings = [],[]
    for row in result["volumes"]:
        fraction = row["free_bytes"] / row["total_bytes"] if row["total_bytes"] else 0.
        for label,value in (("free_bytes",row["free_bytes"]),("free_inodes",row["free_inodes"]),("free_fraction",fraction)):
            if value is None:
                if policy["min_"+label]:
                    reasons.append(row["role"]+".inode_capacity_unavailable")
            elif value < policy[("stop_" if admitted else "min_")+label]:
                reasons.append(row["role"]+"."+label)
            elif admitted and value < policy["min_"+label]:
                warnings.append(row["role"]+"."+label)
        if row["io_latency_s"] > policy["max_io_latency_s"]:
            reasons.append(row["role"]+".io_latency")
    if result["usage"]["bytes"] > policy["max_run_bytes"]:
        reasons.append("output.run_quota")
    if result["usage"]["largest_log_bytes"] > policy["max_log_file_bytes"]:
        reasons.append("output.log_quota")
    return {"state":"failed" if reasons else "warning" if warnings else "ready", "reasons":reasons,"warnings":warnings}
