# Which session created a PR? Deterministic, from facts on disk: the EARLIEST top-level (or sub-agent, mapped to its parent) Claude transcript
# that mentions the PR URL, excluding review sessions (router review threads, review worktrees). The creator prints the URL when it opens the PR.
# Windows-only: the transcript and state paths are built with backslashes.
# usage: python -I pr-origin.py <pr-url> [<createdAt ISO>]   -> one JSON line {session, thread, name} (thread null when the session has none)
import glob, json, os, re, sys
from datetime import datetime
# Paths (same env names and defaults as tools/paths.ps1): AUTOREVIEW_SOURCE_ROOT (<home>\source), AUTOREVIEW_LEGACY_STATE (<source>\_claude\state), AUTOREVIEW_ROUTER_STATE (<source>\discord-router\state\router)
H = os.path.expanduser('~'); SRC = os.environ.get('AUTOREVIEW_SOURCE_ROOT') or os.path.join(H, 'source')
R = os.environ.get('AUTOREVIEW_ROUTER_STATE') or os.path.join(SRC, 'discord-router', 'state', 'router')
CACHE = os.path.join(os.environ.get('AUTOREVIEW_LEGACY_STATE') or os.path.join(SRC, '_claude', 'state'), 'pr-origin.json')
url = sys.argv[1]
if not re.fullmatch(r'https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/\d+', url): sys.exit('pr-origin: unexpected PR url')
created = datetime.fromisoformat(sys.argv[2].replace('Z', '+00:00')).timestamp() if len(sys.argv) > 2 else 0
def load(p, d):
    # a missing file is the default; a file that exists but cannot be read or parsed stops the run (exit 1, reason on stderr) instead of acting on defaults
    if not os.path.exists(p): return d
    try:
        with open(p, encoding='utf-8-sig') as fh: return json.load(fh)
    except (OSError, ValueError) as e: sys.exit(f'pr-origin: cannot read {p}: {e}')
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
    pats = [re.compile(re.escape(n) + rb'(?!\d)') for n in needles]   # pull/12 must not match pull/123
    best = None
    for f in glob.glob(H + r'\.claude\projects\*\**\*.jsonl', recursive=True):
        if 'autoreview' in f or '--worktrees-review-' in f or 'pr-review' in f or os.path.getmtime(f) < created: continue
        parts = f.split(chr(92)); sid = parts[-3] if 'subagents' in parts else parts[-1][:-6]
        if sid in skip_sids: continue
        try:
            with open(f, 'rb') as fh: data = fh.read()
        except OSError as e:   # a transcript being rotated or locked: skip it, say so
            print(f'pr-origin: skipped {f}: {e}', file=sys.stderr); continue
        hits = [m.start() for m in (p.search(data) for p in pats) if m]
        if not hits: continue
        i = min(hits)
        ls = data.rfind(b'\n', 0, i) + 1; m = re.search(rb'"timestamp":"([^"]+)"', data[ls:data.find(b'\n', i)] if True else b'')
        ts = m.group(1).decode() if m else '9999'
        if best is None or ts < best[0]: best = (ts, sid)
    out = {'session': best[1] if best else None}
    if best:
        cache[url] = out; tmp = CACHE + '.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as fh: json.dump(cache, fh, indent=1)
            os.replace(tmp, CACHE)
        except OSError as e: sys.exit(f'pr-origin: cannot write {CACHE}: {e}')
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
