"""Create a private local archive of explicit, closed-run artifact selections."""
import hashlib
import json
import os
from pathlib import Path
import re
import tarfile
import tempfile

from metaos_runtime.process import alive
from .sample import ordinary


def archive(source,output,includes,*,max_bytes):
    source,output = ordinary(source),Path(output).absolute()
    manifest_path = output.with_name(output.name+'.manifest.json')
    if (output.exists() or manifest_path.exists() or manifest_path.is_symlink() or output.is_relative_to(source) or output.is_symlink()
            or any(p.is_symlink() for p in output.parents) or type(max_bytes) is not int or max_bytes<1024):
        raise ValueError('Use a new external archive path and a positive size budget')
    marker = source/'run.json'
    if marker.is_symlink() or not marker.is_file():
        raise ValueError('Missing ordinary run closure evidence')
    report = json.loads(marker.read_text())
    if (not isinstance(report,dict) or report.get('status') not in {'application_completed','application_failed','infrastructure_error','cancelled'}
            or report.get('cleanup_confirmed') is not True):
        raise ValueError('Archive only a run with confirmed closure')
    identities = []
    for row in report.get('processes',[]):
        identity = row.get('identity')
        if isinstance(identity,list) and len(identity)==2:
            identity = {'pid':row['pid'],'start_ticks':identity[0],'boot_id':identity[1].strip()}
        if (not isinstance(identity,dict) or set(identity)!={'pid','start_ticks','boot_id'}
                or type(identity['pid']) is not int or identity['pid']<=0
                or not re.fullmatch('[0-9]+',str(identity['start_ticks']))
                or not re.fullmatch('[a-f0-9-]{36}',str(identity['boot_id'])) or alive(identity)):
            raise ValueError('Run process closure is not established')
        identities.append(identity)
    if not identities:
        raise ValueError('Missing run process evidence')
    files,entries = {},0
    for include in includes:
        relative = Path(include)
        if relative.is_absolute() or '..' in relative.parts or str(relative) in {'.',''}:
            raise ValueError('Select explicit relative artifact paths')
        selected = source/relative
        if not selected.exists():
            raise ValueError('Selected artifact is missing')
        for path in ([selected] if selected.is_file() else selected.rglob('*')):
            entries += 1
            if entries>100000:
                raise ValueError('Archive entry limit exceeded')
            if path.is_symlink() or any(p.is_symlink() for p in path.parents if p.is_relative_to(source)):
                raise ValueError('Linked archive input')
            if path.is_dir():
                continue
            name = path.relative_to(source).as_posix()
            if (not path.is_file() or any(p.startswith('.env') for p in path.relative_to(source).parts)
                    or path.name in {'credentials.json','native.env','worker-token.json','id_rsa','id_ed25519'}
                    or path.suffix in {'.key','.pem'} or 'credentials' in path.name):
                raise ValueError('Secret or nonordinary archive input')
            info = path.stat()
            files[name] = {'size_bytes':info.st_size,'signature':(info.st_dev,info.st_ino,info.st_mtime_ns,info.st_ctime_ns)}
    total = sum(row['size_bytes'] for row in files.values())
    estimate = total+len(files)*10240+1024*1024
    if not files or estimate>max_bytes:
        raise ValueError('Archive size budget exceeded')
    ordinary(output.parent)
    capacity = os.statvfs(output.parent)
    if capacity.f_bavail*capacity.f_frsize < estimate+1024*1024:
        raise ValueError('Insufficient destination archive space')
    fd, temporary = tempfile.mkstemp(prefix='.metaos-archive-',dir=output.parent)
    os.close(fd)
    temporary = Path(temporary)
    try:
        with tarfile.open(temporary,'w',format=tarfile.PAX_FORMAT) as tar:
            for name,row in sorted(files.items()):
                path = source/name
                digest = hashlib.sha256()
                with path.open('rb') as stream:
                    for block in iter(lambda:stream.read(1024*1024),b''):
                        digest.update(block)
                row['sha256'] = digest.hexdigest()
                tar.add(path,arcname=name,recursive=False)
                info = path.stat()
                if info.st_size!=row['size_bytes'] or (info.st_dev,info.st_ino,info.st_mtime_ns,info.st_ctime_ns)!=row['signature']:
                    raise ValueError('Artifact changed during archive')
            # Verify archived bytes themselves, rather than trusting pre-read
            # hashes in the presence of file replacement/concurrent writes.
        with tarfile.open(temporary,'r') as tar:
            for name,row in files.items():
                digest = hashlib.sha256()
                with tar.extractfile(name) as stream:
                    for block in iter(lambda:stream.read(1024*1024),b''):
                        digest.update(block)
                if digest.hexdigest()!=row['sha256']:
                    raise ValueError('Archive byte identity changed')
        with temporary.open('rb') as stream:
            os.fsync(stream.fileno())
        # Exclusive publication; never overwrite a concurrent output.
        os.link(temporary,output)
        manifest = {'api':'metaos.storage-archive/v1','archive':str(output),'size_bytes':output.stat().st_size,
            'source':str(source),'source_modified':False,'sanitized_diagnostic_export':False,
            'files':{name:{k:v for k,v in row.items() if k!='signature'} for name,row in files.items()}}
        descriptor = os.open(manifest_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        with os.fdopen(descriptor,'w') as stream:
            json.dump(manifest,stream,indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        return manifest
    finally:
        temporary.unlink(missing_ok=True)
