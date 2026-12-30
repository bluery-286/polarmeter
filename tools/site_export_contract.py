#!/usr/bin/env python3
"""site_export serves the public files and nothing else."""
import json
import os
import subprocess
import tempfile
from pathlib import Path

from site_export import REQUIRED, export

ENV = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}


def tree(root, files):
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding='utf-8')
    for args in (['init', '-q'], ['add', '-A', '-f'], ['commit', '-q', '-m', 'x']):
        subprocess.run(['git', '-C', str(root), *args], check=True, env=ENV)


good = {name: '{}' if name.endswith('.json') else '<p>ok</p>' for name in REQUIRED}
secretive = {'tools/__pycache__/a.cpython-312.pyc': 'x', 'tools/a.py': 'x', 'testflight/last-known-good-snapshot.json': '{}',
             '.github/workflows/a.yml': 'x', 'notes.json': '{}', 'img/../a.py'.replace('../', ''): 'x', '_worker.js': 'x', 'CNAME': 'x'}
with tempfile.TemporaryDirectory() as tmp:
    repo, out = Path(tmp, 'repo'), Path(tmp, 'out')
    repo.mkdir()
    tree(repo, {**good, **secretive, 'market-news.json': '{}', 'img/markets-ko.jpg': 'x'})
    dropped = export(str(repo), 'HEAD', out, 'w')
    served = {str(p.relative_to(out / 'site')) for p in (out / 'site').rglob('*') if p.is_file()}
    assert served == set(REQUIRED) | {'market-news.json', 'img/markets-ko.jpg', '_headers', '_redirects'}, served
    assert set(dropped) == set(secretive) - {'CNAME'}, dropped
    config = json.loads((out / 'wrangler.json').read_text())
    assert config['workers_dev'] is False and 'routes' not in config and config['assets']['html_handling'] == 'none'
    # A second export starts from an empty folder: a file that is gone from the tree is gone from the site.
    subprocess.run(['git', '-C', str(repo), 'rm', '-q', 'market-news.json'], check=True)
    subprocess.run(['git', '-C', str(repo), 'commit', '-q', '-m', 'y'], check=True, env=ENV)
    export(str(repo), 'HEAD', out, 'w')
    assert not (out / 'site/market-news.json').exists()
for broken in ({k: v for k, v in good.items() if k != 'privacy.html'}, {**good, 'health.json': '{'}):
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp, 'repo')
        repo.mkdir()
        tree(repo, broken)
        try:
            export(str(repo), 'HEAD', Path(tmp, 'out'), 'w')
        except (SystemExit, ValueError):
            continue
        raise AssertionError('a broken site must not be exported')
print('PASS site export: public files only, required files, no leftovers')
