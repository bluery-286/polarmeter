#!/usr/bin/env python3
"""Export only the files the public site may serve, from the published tree, ready for `wrangler deploy`.

The allow-list is the point: before 2026-12-30 the publish step also uploaded tools/__pycache__/*.pyc
(compiled server code) and a testflight/ working copy, so closing the repository alone would still have
served the code. A file that is not listed is left out and named in the log.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ALLOWED = re.compile(
    r'(?:index|privacy|terms|support)\.html|en/index\.html|styles\.css|robots\.txt|sitemap\.xml|README\.md'
    r'|img/[a-z0-9-]+\.(?:jpg|png|svg|webp)'
    r'|(?:market-snapshot-latest|market-snapshot-manifest|market-news|official-links|health)\.json')
# GitHub Pages control files: nothing reads them over HTTP.
SILENT = {'CNAME', '.nojekyll'}
REQUIRED = ('index.html', 'en/index.html', 'privacy.html', 'terms.html', 'support.html',
            'market-snapshot-latest.json', 'market-snapshot-manifest.json', 'health.json')
TYPES = (('/*.json', 'application/json'), ('/*.html', 'text/html'), ('/', 'text/html'), ('/en/', 'text/html'),
         ('/privacy', 'text/html'), ('/terms', 'text/html'), ('/support', 'text/html'),
         ('/*.css', 'text/css'), ('/*.txt', 'text/plain'), ('/*.md', 'text/markdown'))
# Same answers as GitHub Pages gave: 10 minute cache, open CORS, UTF-8 types.
HEADERS = '/*\n  Cache-Control: max-age=600\n  Access-Control-Allow-Origin: *\n' + ''.join(
    f'{path}\n  ! Content-Type\n  Content-Type: {kind}; charset=utf-8\n' for path, kind in TYPES)
REDIRECTS = '''/ /index.html 200
/en/ /en/index.html 200
/en /en/ 301
/privacy /privacy.html 200
/terms /terms.html 200
/support /support.html 200
'''


def git(repo: str, *args: str) -> bytes:
    return subprocess.run(['git', '-C', repo, *args], check=True, capture_output=True).stdout


def export(repo: str, ref: str, out: Path, worker: str) -> list[str]:
    """Write out/site and out/wrangler.json; return the names that were left out."""
    site = out / 'site'
    if site.exists():
        shutil.rmtree(site)
    site.mkdir(parents=True)
    left_out = []
    for row in git(repo, 'ls-tree', '-r', '-z', ref).decode('utf-8').split('\0'):
        if not row:
            continue
        meta, name = row.split('\t', 1)
        mode, kind, blob = meta.split()
        if name in SILENT:
            continue
        if not ALLOWED.fullmatch(name) or kind != 'blob' or mode != '100644':
            left_out.append(name)
            continue
        target = site / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(git(repo, 'cat-file', 'blob', blob))
    missing = [name for name in REQUIRED if not (site / name).is_file()]
    if missing:
        raise SystemExit(f'site export: required files missing: {missing}')
    for path in site.glob('*.json'):
        json.loads(path.read_text(encoding='utf-8'))
    (site / '_headers').write_text(HEADERS, encoding='utf-8')
    (site / '_redirects').write_text(REDIRECTS, encoding='utf-8')
    (out / 'wrangler.json').write_text(json.dumps({
        'name': worker, 'compatibility_date': '2026-10-01', 'workers_dev': False, 'preview_urls': False,
        'assets': {'directory': './site', 'html_handling': 'none', 'not_found_handling': '404-page'},
    }), encoding='utf-8')
    return left_out


if __name__ == '__main__':
    repo, ref, out, worker = sys.argv[1:]
    dropped = export(repo, ref, Path(out), worker)
    print('site export: ready' + (f'; left out {len(dropped)}: {sorted(dropped)[:8]}' if dropped else ''))
