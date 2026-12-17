"""Open-finding threads for the PR autoreview. Standard: standards/build/automated-review.md.
fetch  <pr-url> <me> <prior.json>                   open (unresolved) finding threads this account started, with replies
filter <findings.json> <match.json> <prior.json> <replies.json>
                                                     drop findings the match step tied to an open thread (not posted again);
                                                     write the rebuttals allowed to be posted (once per thread, only after an author reply)
reply  <pr-url> <replies.json>                      post those rebuttals in their threads
Never resolves a thread. Run with python -I."""
import json, re, subprocess, sys

HDR = re.compile(r"^#### ([CI])[0-9]+:")
Q = """query($o:String!,$n:String!,$p:Int!,$c:String){repository(owner:$o,name:$n){pullRequest(number:$p){
reviewThreads(first:100,after:$c){nodes{id isResolved comments(first:50){nodes{databaseId author{login} body}}}
pageInfo{hasNextPage endCursor}}}}}"""


def gh(args):
    r = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", timeout=120)
    if r.returncode:
        raise SystemExit(f"gh {args[:2]} failed: {r.stderr.strip()}")
    return r.stdout


def pr_parts(url):
    m = re.match(r"https://github\.com/([^/]+)/([^/]+)/pull/(\d+)", url)
    if not m:
        raise SystemExit("bad PR url")
    return m.group(1), m.group(2), int(m.group(3))


def fetch(url, me):
    o, n, p = pr_parts(url)
    out, cur = [], None
    while True:
        args = ["api", "graphql", "-F", f"o={o}", "-F", f"n={n}", "-F", f"p={p}", "-f", f"query={Q}"]
        if cur:
            args += ["-f", f"c={cur}"]
        t = json.loads(gh(args))["data"]["repository"]["pullRequest"]["reviewThreads"]
        for th in t["nodes"]:
            cs = th["comments"]["nodes"]
            if th["isResolved"] or not cs or (cs[0]["author"] or {}).get("login") != me or not HDR.match(cs[0]["body"]):
                continue
            rep = [{"by": (c["author"] or {}).get("login"), "body": c["body"]} for c in cs[1:]]
            out.append({"thread_id": th["id"], "comment_id": cs[0]["databaseId"], "finding": cs[0]["body"], "replies": rep,
                        "rebutted": any(r["by"] == me for r in rep), "author_replied": any(r["by"] != me for r in rep)})
        if not t["pageInfo"]["hasNextPage"]:
            return out
        cur = t["pageInfo"]["endCursor"]


def load(p):
    return json.load(open(p, encoding="utf-8-sig"))


def filt(findings_p, match_p, prior_p, replies_p):
    doc, prior = load(findings_p), {t["thread_id"]: t for t in load(prior_p)}
    hashes = {f["content_hash"] for f in doc["findings"]}
    drop, replies = set(), []
    for m in (load(match_p).get("matches") or []):
        t = prior.get(m.get("thread_id"))
        if m.get("content_hash") not in hashes or not t:
            continue  # unknown ids are ignored: the finding stays posted
        drop.add(m["content_hash"])
        text = sanitize(str(m.get("rebuttal") or ""))
        # the no-ping-pong rule lives here, not in the model: one reply per thread, and only to an author reply
        if m.get("action") == "rebut" and text and not t["rebutted"] and t["author_replied"] and t["thread_id"] not in {r["thread_id"] for r in replies}:
            replies.append({"thread_id": t["thread_id"], "comment_id": t["comment_id"], "text": text})
    doc["findings"] = [f for f in doc["findings"] if f["content_hash"] not in drop]
    json.dump(doc, open(findings_p, "w", encoding="utf-8"), indent=1)
    json.dump(replies, open(replies_p, "w", encoding="utf-8"))
    print(f"suppressed {len(drop)} finding(s) already open in threads, {len(replies)} rebuttal(s) to post")


def sanitize(text):
    """Rebuttal text is model output steered by untrusted author replies and goes to a public thread: no links (an exfiltration
    channel), no @mentions, no code fences, at most 1200 characters."""
    text = re.sub(r"https?://\S+", "[link removed]", text)
    text = re.sub(r"@(\w)", "@\u200b\\1", text)
    return text.replace("```", "'''").strip()[:1200]


def reply(url, replies_p):
    o, n, _ = pr_parts(url)
    _, _, p = pr_parts(url)
    for r in load(replies_p):
        print(json.loads(gh(["api", "-X", "POST", f"repos/{o}/{n}/pulls/{p}/comments/{r['comment_id']}/replies", "-f", f"body={r['text']}"]))["html_url"])


if __name__ == "__main__":
    c, a = sys.argv[1], sys.argv[2:]
    if c == "fetch":
        json.dump(fetch(a[0], a[1]), open(a[2], "w", encoding="utf-8"), indent=1)
    elif c == "filter":
        filt(*a)
    elif c == "reply":
        reply(*a)
    else:
        raise SystemExit(__doc__)
