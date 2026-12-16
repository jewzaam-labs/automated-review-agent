# Which session created a PR? Deterministic, from facts on disk: the EARLIEST top-level (or sub-agent, mapped to its parent) Claude transcript
# that mentions the PR URL, excluding review sessions (router review threads, review worktrees). The creator prints the URL when it opens the PR.
# usage: python -I pr-origin.py <pr-url> [<createdAt ISO>]   -> one JSON line {session, thread, name} (thread null when the session has none)
import glob, json, os, re, sys
from datetime import datetime
H = r'C:\Users\thele'; R = r'C:\Users\thele\source\discord-router\state\router'; CACHE = r'C:\Users\thele\source\_claude\state\pr-origin.json'
url = sys.argv[1]; created = datetime.fromisoformat(sys.argv[2].replace('Z', '+00:00')).timestamp() if len(sys.argv) > 2 else 0
def load(p, d):
    try: return json.load(open(p, encoding='utf-8-sig'))
    except Exception: return d
cache = load(CACHE, {})
threads = load(R + r'\threads.json', {}); sess = load(R + r'\sessions.json', {})
by_sid = {v['sessionId']: t for t, v in threads.items() if v.get('sessionId')}
if url in cache and cache[url].get('session'):
    out = {'session': cache[url]['session']}
else:
    skip_sids = {threads[t]['sessionId'] for t, m in sess.items() if m.get('review') and t in threads}
    # jewzaam-labs repos are the owner's own and PRs keep their old URL after a move between the two orgs: match the PR under either owner
    _m = re.match(r'https://github\.com/([^/]+)/([^/]+)/pull/(\d+)', url)
    needles = [url.encode()] + ([f'https://github.com/{o}/{_m.group(2)}/pull/{_m.group(3)}'.encode() for o in ('jewzaam', 'jewzaam-labs') if o != _m.group(1)] if _m and _m.group(1) in ('jewzaam', 'jewzaam-labs') else [])
    best = None
    for f in glob.glob(H + r'\.claude\projects\*\**\*.jsonl', recursive=True):
        if 'autoreview' in f or '--worktrees-review-' in f or 'pr-review' in f or os.path.getmtime(f) < created: continue
        parts = f.split(chr(92)); sid = parts[-3] if 'subagents' in parts else parts[-1][:-6]
        if sid in skip_sids: continue
        try: data = open(f, 'rb').read()
        except OSError: continue
        hits = [h for h in (data.find(n) for n in needles) if h >= 0]
        if not hits: continue
        i = min(hits)
        ls = data.rfind(b'\n', 0, i) + 1; m = re.search(rb'"timestamp":"([^"]+)"', data[ls:data.find(b'\n', i)] if True else b'')
        ts = m.group(1).decode() if m else '9999'
        if best is None or ts < best[0]: best = (ts, sid)
    out = {'session': best[1] if best else None}
    if best: cache[url] = out; json.dump(cache, open(CACHE, 'w', encoding='utf-8'), indent=1)
t = by_sid.get(out['session']) if out['session'] else None   # thread looked up fresh: it may have been closed or created since
out['thread'] = t; out['name'] = (sess.get(t) or {}).get('name') if t else None
# discord-agent-hub sessions: the runner maps hub thread id (key) -> Claude session id; a closed hub thread has no entry
hub = None
if out['session'] and not t:
    runner = load(os.path.join(os.environ.get('LOCALAPPDATA', H + r'\AppData\Local'), 'discord-agent-runner', 'sessions.json'), {})
    for v in (runner.get('sessions') or [] if isinstance(runner, dict) else []):   # a list of session records with key and sessionId
        if isinstance(v, dict) and v.get('sessionId') == out['session']: hub = v.get('key')
out['hub'] = hub
print(json.dumps(out))
