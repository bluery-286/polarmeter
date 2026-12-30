#!/usr/bin/env python3
"""Every program that reads our own site names itself: Cloudflare answers the default Python-urllib name with 403."""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import polarmeter_beta_ops_smoke as smoke
import polarmeter_free_cache_worker as worker
import polarmeter_github_pages_prepare as prepare

ROOT = Path(__file__).resolve().parent.parent
BODY = json.dumps({'generatedAt': '2026-12-30T12:00:00Z'}).encode()


class Edge(BaseHTTPRequestHandler):
    def do_GET(self):
        refused = self.headers.get('User-Agent', '').startswith('Python-urllib')
        self.send_response(403 if refused else 200)
        self.end_headers()
        self.wfile.write(b'error code: 1010' if refused else BODY)

    def log_message(self, *args):
        pass


server = HTTPServer(('127.0.0.1', 0), Edge)
threading.Thread(target=server.serve_forever, daemon=True).start()
base = f'http://127.0.0.1:{server.server_port}'
expected = json.loads(BODY)
assert worker.load_previous_public_snapshot(None, None, 'x.json', base + '/x.json') == expected
assert set(prepare.read_remote_public_files(base)) == set(prepare.PUBLIC_FILES)
assert smoke.fetch_json(base, 'x.json') == expected

# The three readers written inside the workflow, run as they are against the same refusing server.
import urllib.request
flow = (ROOT / '.github/workflows/polarmeter-cache-pages.yml').read_text(encoding='utf-8')
calls = re.findall(r'urllib\.request\.Request\((.*?)headers=(\{[^}]*\})', flow, re.S)
assert len(calls) == flow.count('urllib.request.Request(') == flow.count('urllib.request.urlopen(request') == flow.count('urlopen(') == 3, len(calls)
for _, headers in calls:
    with urllib.request.urlopen(urllib.request.Request(base + '/x.json', headers=eval(headers)), timeout=5) as response:
        assert json.loads(response.read()) == expected
server.shutdown()

# Cloudflare rewrites a bare address in the page body unless it is marked.
for page in (ROOT / 'github-pages-site').rglob('*.html'):
    text = re.sub(r'<!--email_off-->.*?<!--/email_off-->', '', page.read_text(encoding='utf-8'), flags=re.S)
    assert not re.search(r'[\w.]+@[\w-]+\.\w+', text), page
print('public reader contract: ok')
