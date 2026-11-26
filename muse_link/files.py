import hashlib
import json
import os
import mimetypes
from pathlib import Path
from urllib.parse import quote
import requests

MAX_BYTES = 100 << 20


class Files:
    def __init__(self, cfg):
        self.cfg = cfg
        self.epoch = 0

    def request(self, method, job, suffix='', **kwargs):
        url = self.cfg.http_url + '/api/tool-jobs/' + quote(job['id'], safe='') + '/files' + suffix
        headers = kwargs.pop('headers', {})
        headers.update({'Authorization': 'Bearer ' + self.cfg.token, 'X-Executor-Id': self.cfg.executor,
                        'X-Executor-Epoch': str(self.epoch), 'X-Assignment-Id': job['task']['assignment_id']})
        with requests.Session() as session:
            session.trust_env = False
            r = session.request(method, url, headers=headers, timeout=(10, 120), allow_redirects=False, **kwargs)
        if not 200 <= r.status_code < 300:
            r.close()
            raise ValueError('job file request rejected')
        return r

    def download(self, job, directory):
        refs = job['task']['input_files']
        if len(refs) > 20:
            raise ValueError('too many input files')
        out = []
        for index, ref in enumerate(refs):
            name = Path(ref['filename']).name
            if not name or name in ('.', '..') or '\\' in name or not 0 <= ref['size'] <= MAX_BYTES:
                raise ValueError('invalid input file')
            path = directory / f'{index}-{name}'
            temp = path.with_name(path.name + '.part')
            total, digest = 0, hashlib.sha256()
            try:
                with self.request('GET', job, '/' + quote(ref['file_id'], safe=''), stream=True) as r, temp.open('wb') as f:
                    for chunk in r.iter_content(65536):
                        total += len(chunk)
                        if total > ref['size']:
                            raise ValueError('input too large')
                        digest.update(chunk)
                        f.write(chunk)
                    f.flush()
                    os.fsync(f.fileno())
                if total != ref['size'] or digest.hexdigest() != ref['sha256']:
                    raise ValueError('input integrity mismatch')
                os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)
            out.append({**ref, 'path': str(path)})
        return out

    def upload(self, job, directory):
        refs = []
        for index, raw in enumerate(job['result']['attachments']):
            path = Path(raw).resolve()
            if not path.is_relative_to(directory.resolve()) or not path.is_file():
                raise ValueError('output outside job directory or not a file')
            snapshot = directory.parent / f'output-snapshot-{index}'
            if not snapshot.exists():
                with path.open('rb') as f:
                    content = f.read(MAX_BYTES + 1)
                if len(content) > MAX_BYTES:
                    raise ValueError('output too large')
                temp = snapshot.with_suffix('.part')
                with temp.open('wb') as f:
                    f.write(content)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(temp, snapshot)
            content = snapshot.read_bytes()
            sha = hashlib.sha256(content).hexdigest()
            metadata = {'filename': path.name, 'mime_type': mimetypes.guess_type(path.name)[0] or 'application/octet-stream',
                        'size': len(content), 'sha256': sha}
            key = hashlib.sha256(f'{job["id"]}:{index}:{sha}'.encode()).hexdigest()
            with self.request('POST', job, headers={'Idempotency-Key': key}, files=[
                    ('metadata', (None, json.dumps(metadata), 'application/json')),
                    ('file', (path.name, content, metadata['mime_type']))]) as r:
                ref = r.json()
            if any(ref.get(k) != v for k, v in metadata.items()) or not ref.get('file_id'):
                raise ValueError('output reference mismatch')
            refs.append(ref)
        return refs
