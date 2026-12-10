#!/usr/bin/env python3
"""
readme.py — the backend behind github.com/Animesh0764.

This profile is an API. Visitors open an issue titled like an HTTP request
("GET /stack"), a GitHub Action runs `readme.py handle`, which replies on the
issue with an HTTP-style response, closes it, logs the request and rebuilds
the README.

Commands
  build              rebuild README.md + assets/status-*.svg
  header             rebuild assets/header-*.svg
  handle             handle the issue in $GITHUB_EVENT_PATH, then build
  simulate METHOD PATH [--user U] [--body B]
                     run a request locally, print the response, don't call GitHub

Stdlib only. No dependencies, nothing to install.
"""
from __future__ import annotations

import html
import json
import os
import re
import statistics
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "data" / "state.json"
PROFILE = ROOT / "data" / "profile.json"
TEMPLATE = ROOT / "templates" / "README.tmpl.md"
README = ROOT / "README.md"
ASSETS = ROOT / "assets"

OWNER = os.environ.get("PROFILE_OWNER", "Animesh0764")
REPO = os.environ.get("PROFILE_REPO", f"{OWNER}/{OWNER}")
TOKEN = os.environ.get("GITHUB_TOKEN", "")

RATE_LIMIT = 5            # requests per user ...
RATE_WINDOW = 3600        # ... per hour
GUESTBOOK_KEEP = 6
LOG_KEEP = 8
MAX_MSG = 72

NOW = datetime.now(timezone.utc)


# ───────────────────────────── io ─────────────────────────────

def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def gh(method: str, url: str, body: dict | None = None) -> dict:
    if not TOKEN:
        raise RuntimeError("GITHUB_TOKEN not set")
    if not url.startswith("http"):
        url = "https://api.github.com" + url
    req = urllib.request.Request(
        url,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "readme.py",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


def contributions() -> list[dict]:
    """Daily contribution counts for the last ~year, oldest first."""
    offline = os.environ.get("CONTRIB_FILE")
    if offline:
        return json.loads(Path(offline).read_text())
    q = """query($login:String!){user(login:$login){contributionsCollection{
      contributionCalendar{weeks{contributionDays{date contributionCount}}}}}}"""
    data = gh("POST", "/graphql", {"query": q, "variables": {"login": OWNER}})
    weeks = data["data"]["user"]["contributionsCollection"]["contributionCalendar"]["weeks"]
    return [
        {"date": d["date"], "count": d["contributionCount"]}
        for w in weeks for d in w["contributionDays"]
    ]


# ─────────────────────────── metrics ──────────────────────────

def metrics(days: list[dict], state: dict) -> dict:
    today = NOW.date().isoformat()
    days = [d for d in days if d["date"] <= today]
    last30 = days[-30:]
    streak = 0
    for d in reversed(days):
        if d["count"] > 0:
            streak += 1
        elif d["date"] == today:   # today isn't over yet
            continue
        else:
            break
    lat = state.get("latencies", [])
    last_active = next((d["date"] for d in reversed(days) if d["count"] > 0), None)
    return {
        "days90": days[-90:],
        "commits30": sum(d["count"] for d in last30),
        "active30": sum(1 for d in last30 if d["count"] > 0),
        "commits7": sum(d["count"] for d in days[-7:]),
        "streak": streak,
        "last_active": last_active,
        "requests": state.get("requests", 0),
        "p50": statistics.median(lat) if lat else None,
    }


# ─────────────────────────── routing ──────────────────────────

REQ = re.compile(r"^\s*(GET|POST|PUT|PATCH|DELETE|BREW|HEAD|OPTIONS)\s+(/[\w\-/]*)\s*$", re.I)

STATUS_TEXT = {
    200: "OK", 201: "Created", 202: "Accepted", 400: "Bad Request", 403: "Forbidden",
    404: "Not Found", 405: "Method Not Allowed", 418: "I'm a teapot",
    429: "Too Many Requests",
}


def clean_message(text: str) -> str:
    """Guestbook text is untrusted and ends up on a public profile."""
    text = re.sub(r"<[^>]*>", "", text)
    text = re.sub(r"https?://\S+|www\.\S+|\b\S+\.(com|io|dev|net|org|xyz|in|co|me|ly|gg)\b\S*", "", text, flags=re.I)
    text = re.sub(r"[<>\[\]()`*_#|\\~@!]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:MAX_MSG].strip()


def extract_message(body: str) -> str:
    body = re.sub(r"<!--.*?-->", "", body or "", flags=re.S)
    m = re.search(r"message:[ \t]*(.*)", body, re.I)
    raw = m.group(1) if m else body.strip()
    return clean_message(raw.splitlines()[0] if raw.strip() else "")


def rate_limited(state: dict, user: str) -> int | None:
    """Sliding-window limiter. Returns seconds until retry, or None."""
    if user == OWNER:
        return None
    hits = [t for t in state.setdefault("ratelimit", {}).get(user, []) if NOW.timestamp() - t < RATE_WINDOW]
    state["ratelimit"][user] = hits
    if len(hits) >= RATE_LIMIT:
        return int(RATE_WINDOW - (NOW.timestamp() - hits[0])) + 1
    hits.append(NOW.timestamp())
    return None


def route(method: str, path: str, user: str, body: str, state: dict, prof: dict, m: dict):
    """Returns (status, payload, extra_headers)."""
    path = "/" + path.strip("/").lower()
    method = method.upper()
    routes = prof["routes"]

    if path == "/coffee":
        if method == "BREW":
            return 418, {"error": "I'm a teapot", "rfc": "2324", "suggestion": "try chai"}, {}
        return 405, {"error": "coffee must be brewed", "allow": "BREW"}, {"allow": "BREW"}

    if method == "DELETE":
        return 403, {"error": "nice try. prod is fine."}, {}
    if path not in routes:
        return 404, {"error": f"no route {path}", "try": sorted(routes) + ["/coffee"]}, {}
    if method != routes[path]:
        return 405, {"error": f"{method} not allowed on {path}"}, {"allow": routes[path]}

    if path == "/whoami":
        return 200, prof["whoami"], {}
    if path == "/stack":
        return 200, prof["stack"], {}
    if path == "/projects":
        return 200, {"count": len(prof["projects"]), "items": [
            {k: p[k] for k in ("name", "what", "stack", "url")} for p in prof["projects"]
        ]}, {}
    if path == "/now":
        return 200, {
            **prof["now"],
            "commits_last_7d": m["commits7"],
            "current_streak_days": m["streak"],
            "last_active": m["last_active"],
            "as_of": NOW.strftime("%Y-%m-%dT%H:%MZ"),
        }, {}
    if path == "/guestbook":
        msg = extract_message(body)
        if len(msg) < 2:
            return 400, {"error": "empty message", "usage": "put your message after 'message:' in the issue body"}, {}
        book = state.setdefault("guestbook", [])
        book.insert(0, {"user": user, "msg": msg, "at": NOW.strftime("%Y-%m-%d")})
        del book[GUESTBOOK_KEEP:]
        return 201, {"created": {"user": user, "message": msg}, "visible_on": f"https://github.com/{OWNER}"}, {}
    if path == "/hire":
        return 202, {
            "accepted": True,
            "note": "queued for a human. Animesh gets a notification and replies on this issue.",
            "faster": prof["whoami"]["contact"],
        }, {"x-keep-open": "true"}
    return 404, {"error": "unreachable"}, {}


def render_response(status: int, payload: dict, headers: dict, latency: float) -> str:
    head = [f"HTTP/1.1 {status} {STATUS_TEXT.get(status, '')}",
            "content-type: application/json",
            "x-served-by: github-actions → scripts/readme.py",
            f"x-latency: {latency:.1f}s  (yes, seconds. it's a README)"]
    head += [f"{k}: {v}" for k, v in headers.items() if not k.startswith("x-keep")]
    return (
        "```http\n" + "\n".join(head) + "\n```\n"
        "```json\n" + json.dumps(payload, indent=2, ensure_ascii=False) + "\n```\n"
        f"<sub>logged on [the profile](https://github.com/{OWNER}). "
        "this issue was handled and closed by a bot.</sub>"
    )


def record(state: dict, method: str, path: str, status: int, user: str, latency: float) -> None:
    state["requests"] = state.get("requests", 0) + 1
    log = state.setdefault("log", [])
    log.insert(0, {"t": NOW.strftime("%m-%d %H:%M"), "status": status, "method": method.upper(),
                   "path": path, "user": user, "latency": round(latency, 1)})
    del log[LOG_KEEP:]
    lat = state.setdefault("latencies", [])
    lat.append(round(latency, 1))
    del lat[:-50]


# ──────────────────────────── svg ─────────────────────────────

THEMES = {
    "dark": dict(fg="#e6edf3", muted="#7d8590", faint="#30363d", border="#30363d",
                 accent="#3fb950", accent2="#58a6ff", warn="#d29922", panel="#0d1117"),
    "light": dict(fg="#1f2328", muted="#59636e", faint="#d1d9e0", border="#d1d9e0",
                  accent="#1a7f37", accent2="#0969da", warn="#9a6700", panel="#ffffff"),
}
MONO = "ui-monospace,SFMono-Regular,'SF Mono',Menlo,Consolas,'Liberation Mono',monospace"
SANS = "-apple-system,BlinkMacSystemFont,'Segoe UI','Noto Sans',Helvetica,Arial,sans-serif"
E = html.escape


def header_svg(theme: str, prof: dict) -> str:
    c = THEMES[theme]
    W, CW, FS, LH = 860, 8.4, 14, 24      # width, char width, font size, line height
    x0, y0 = 28, 150
    cmd = prof["header"]["command"]
    lines = prof["header"]["response"]
    out = []

    # typed command: discrete width steps, one per character
    t_start, per_char = 0.5, 0.045
    n = len(cmd)
    widths = ";".join(f"{i * CW:.1f}" for i in range(n + 1))
    keytimes = ";".join(f"{i / n:.4f}" for i in range(n + 1))
    dur = n * per_char
    prompt_w = 4 * CW
    out.append(f'<clipPath id="type"><rect x="{x0 + prompt_w}" y="{y0 - 18}" height="26" width="0">'
               f'<animate attributeName="width" begin="{t_start}s" dur="{dur:.2f}s" values="{widths}" '
               f'keyTimes="{keytimes}" calcMode="discrete" fill="freeze"/></rect></clipPath>')
    out.append(f'<text x="{x0}" y="{y0}" class="p">~ $</text>')
    out.append(f'<text x="{x0 + prompt_w}" y="{y0}" class="t" clip-path="url(#type)">{E(cmd)}</text>')

    t = t_start + dur + 0.35
    for i, line in enumerate(lines):
        y = y0 + LH * (i + 1) + (6 if i > 0 else 4)
        if i == 0:
            body = f'<tspan class="ok">{E(line)}</tspan>'
        elif ":" in line:
            k, v = line.split(":", 1)
            body = f'<tspan class="k">{E(k)}:</tspan><tspan class="v">{E(v)}</tspan>'
        else:
            body = f'<tspan class="v">{E(line)}</tspan>'
        if line.startswith("x-hint"):
            body = f'<tspan class="k">{E(line.split(":",1)[0])}:</tspan><tspan class="hint">{E(line.split(":",1)[1])}</tspan>'
        out.append(f'<text x="{x0}" y="{y}" class="ln" style="animation-delay:{t + i * 0.07:.2f}s">{body}</text>')
    t_end = t + len(lines) * 0.07 + 0.3
    yl = y0 + LH * (len(lines) + 1) + 12
    out.append(f'<g class="ln" style="animation-delay:{t_end:.2f}s"><text x="{x0}" y="{yl}" class="p">~ $</text>'
               f'<rect x="{x0 + prompt_w}" y="{yl - 13}" width="8" height="16" class="cur"/></g>')
    H = yl + 30

    name, tag = prof["header"]["name"], prof["header"]["tagline"]
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" aria-label="{E(name)} — {E(tag)}">
<title>{E(name)} — {E(tag)}</title>
<style>
  .n{{font:600 44px {SANS};fill:{c["fg"]};letter-spacing:-1.2px}}
  .s{{font:400 16px {SANS};fill:{c["muted"]}}}
  .p{{font:600 {FS}px {MONO};fill:{c["accent"]}}}
  .t,.v{{font:400 {FS}px {MONO};fill:{c["fg"]}}}
  .k{{font:400 {FS}px {MONO};fill:{c["muted"]}}}
  .ok{{font:600 {FS}px {MONO};fill:{c["accent"]}}}
  .hint{{font:400 {FS}px {MONO};fill:{c["accent2"]}}}
  .ln{{opacity:0;animation:in .25s ease-out forwards}}
  .cur{{fill:{c["fg"]};animation:blink 1.05s steps(1) infinite}}
  .rise{{opacity:0;animation:rise .7s cubic-bezier(.2,.7,.2,1) forwards}}
  @keyframes in{{from{{opacity:0}}to{{opacity:1}}}}
  @keyframes rise{{from{{opacity:0;transform:translateY(8px)}}to{{opacity:1;transform:none}}}}
  @keyframes blink{{50%{{opacity:0}}}}
  @media (prefers-reduced-motion:reduce){{.ln,.rise{{animation:none;opacity:1}}.cur{{animation:none}}}}
</style>
<g class="rise"><text x="0" y="56" class="n">{E(name)}</text>
<text x="2" y="86" class="s">{E(tag)}</text></g>
<rect x="0.5" y="{y0 - 34}" width="{W - 1}" height="{H - y0 + 33}" rx="10" fill="none" stroke="{c["border"]}"/>
{"".join(out)}
</svg>
'''


def status_svg(theme: str, m: dict) -> str:
    c = THEMES[theme]
    W, H, pad = 860, 250, 28
    days = m["days90"]
    mx = max([d["count"] for d in days] + [1])
    area_w, area_h, base = W - 2 * pad, 70, 128
    step = area_w / max(len(days), 1)
    bw = max(step - 3, 2)
    bars = []
    for i, d in enumerate(days):
        x = pad + i * step
        if d["count"] == 0:
            bars.append(f'<rect x="{x:.1f}" y="{base - 2}" width="{bw:.1f}" height="2" rx="1" fill="{c["faint"]}"/>')
        else:
            h = max(6, (d["count"] / mx) ** 0.6 * area_h)
            dl = 0.25 + i * 0.008
            anim = (f'<animate attributeName="height" values="0;{h:.1f}" dur=".6s" begin="{dl:.3f}s" fill="freeze" '
                    f'calcMode="spline" keySplines=".2 .8 .2 1"/>'
                    f'<animate attributeName="y" values="{base};{base - h:.1f}" dur=".6s" begin="{dl:.3f}s" fill="freeze" '
                    f'calcMode="spline" keySplines=".2 .8 .2 1"/>')
            bars.append(
                f'<rect x="{x:.1f}" y="{base - h:.1f}" width="{bw:.1f}" height="{h:.1f}" rx="1.5" fill="{c["accent"]}">'
                f'<title>{d["date"]}: {d["count"]} contribution{"s" if d["count"] != 1 else ""}</title>{anim}</rect>')
    p50 = f'{m["p50"]:.0f}s' if m["p50"] is not None else "—"
    stats = [
        (str(m["commits30"]), "contributions · 30d"),
        (f'{m["active30"]}/30', "active days"),
        (f'{m["streak"]}d', "current streak"),
        (str(m["requests"]), "api requests served"),
        (p50, "api p50 latency"),
    ]
    col = (W - 2 * pad) / len(stats)
    st = []
    for i, (v, label) in enumerate(stats):
        x = pad + i * col
        if i:
            st.append(f'<line x1="{x - 14:.1f}" y1="166" x2="{x - 14:.1f}" y2="208" stroke="{c["faint"]}"/>')
        st.append(f'<text x="{x:.1f}" y="190" class="v">{E(v)}</text><text x="{x:.1f}" y="208" class="l">{E(label)}</text>')
    stamp = NOW.strftime("%Y-%m-%d %H:%M UTC")
    healthy = m["active30"] > 0
    status = "all systems operational" if healthy else "quiet period · still answering requests"
    dot = c["accent"] if healthy else c["warn"]
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" aria-label="animesh.sys status: {status}">
<title>animesh.sys status — {status}</title>
<style>
  .h{{font:600 15px {MONO};fill:{c["fg"]}}}
  .m{{font:400 12px {MONO};fill:{c["muted"]}}}
  .v{{font:600 22px {SANS};fill:{c["fg"]};letter-spacing:-.4px}}
  .l{{font:400 12px {SANS};fill:{c["muted"]}}}
  .ping{{transform-box:fill-box;transform-origin:center;animation:ping 2s ease-out infinite}}
  @keyframes ping{{0%{{opacity:.6;transform:scale(1)}}80%,100%{{opacity:0;transform:scale(2.6)}}}}
  @media (prefers-reduced-motion:reduce){{.ping{{animation:none;opacity:0}}}}
</style>
<rect x="0.5" y="0.5" width="{W - 1}" height="{H - 1}" rx="10" fill="none" stroke="{c["border"]}"/>
<circle class="ping" cx="{pad + 5}" cy="30" r="5" fill="{dot}"/>
<circle cx="{pad + 5}" cy="30" r="5" fill="{dot}"/>
<text x="{pad + 20}" y="35" class="h">animesh.sys</text>
<text x="{pad + 136}" y="35" class="m">— {E(status)}</text>
<text x="{W - pad}" y="35" class="m" text-anchor="end">contributions / day · last 90 days</text>
{"".join(bars)}
<text x="{pad}" y="146" class="m">90d ago</text>
<text x="{W - pad}" y="146" class="m" text-anchor="end">today</text>
{"".join(st)}
<text x="{pad}" y="{H - 14}" class="m" opacity=".8">regenerated {stamp} · scripts/readme.py on GitHub Actions</text>
</svg>
'''


# ─────────────────────────── readme ───────────────────────────

def issue_link(method: str, path: str, body: str = "") -> str:
    q = {"title": f"{method} {path}"}
    if body:
        q["body"] = body
    return f"https://github.com/{REPO}/issues/new?" + urllib.parse.urlencode(q, quote_via=urllib.parse.quote)


def build_readme(state: dict, prof: dict) -> str:
    tpl = TEMPLATE.read_text()
    gb_body = "message: \n\n<!-- one line, no links. it shows up on the profile. be nice. -->"
    hire_body = "role: \ncompany: \nhow to reach you: \n\n<!-- this one stays open and pings Animesh. -->"
    rows = []
    for ep in prof["endpoints"]:
        body = gb_body if ep["path"] == "/guestbook" else hire_body if ep["path"] == "/hire" else ""
        link = issue_link(ep["method"], ep["path"], body)
        rows.append(f'| [`{ep["method"]} {ep["path"]}`]({link}) | {ep["does"]} |')
    endpoints = "| request | response |\n|:--|:--|\n" + "\n".join(rows)

    log = state.get("log", [])
    if log:
        lines = [f'{e["t"]}Z  {e["status"]}  {e["method"]:<6} {e["path"]:<11} @{e["user"]:<18} {e["latency"]:>5.1f}s'
                 for e in log]
        access = "```c\n" + "\n".join(lines) + "\n```"
    else:
        access = "```c\n// no requests yet. the first one gets logged right here.\n```"

    book = state.get("guestbook", [])
    if book:
        guest = "\n".join(f'> {E(g["msg"])} &nbsp;<sub>— [@{g["user"]}](https://github.com/{g["user"]}) · {g["at"]}</sub>  ' for g in book)
    else:
        guest = f'> <sub>empty. [`POST /guestbook`]({issue_link("POST", "/guestbook", gb_body)}) and you\'re first.</sub>'

    proj = "| service | what it does | built with |\n|:--|:--|:--|\n" + "\n".join(
        f'| [**{p["name"]}**]({p["url"]}) | {p["what"]} | <sub>{p["stack"]}</sub> |' for p in prof["projects"])

    out = (tpl.replace("{{ENDPOINTS}}", endpoints)
              .replace("{{ACCESS_LOG}}", access)
              .replace("{{GUESTBOOK}}", guest)
              .replace("{{PROJECTS}}", proj)
              .replace("{{REPO}}", REPO)
              .replace("{{OWNER}}", OWNER))
    return out


def cmd_build(state=None) -> None:
    prof = load_json(PROFILE, {})
    state = state if state is not None else load_json(STATE, {})
    ASSETS.mkdir(exist_ok=True)
    m = metrics(contributions(), state)
    for th in THEMES:
        (ASSETS / f"status-{th}.svg").write_text(status_svg(th, m))
    README.write_text(build_readme(state, prof))
    print(f"built README · {m['commits30']} contributions/30d · {m['requests']} requests served")


def cmd_header() -> None:
    prof = load_json(PROFILE, {})
    ASSETS.mkdir(exist_ok=True)
    for th in THEMES:
        (ASSETS / f"header-{th}.svg").write_text(header_svg(th, prof))
    print("built header svgs")


def cmd_handle() -> None:
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    issue = event["issue"]
    mreq = REQ.match(issue["title"] or "")
    if not mreq:
        print("not an API request, ignoring")
        return
    method, path = mreq.group(1).upper(), mreq.group(2)
    user = issue["user"]["login"]
    created = datetime.fromisoformat(issue["created_at"].replace("Z", "+00:00"))
    latency = (NOW - created).total_seconds()
    state, prof = load_json(STATE, {}), load_json(PROFILE, {})
    num = issue["number"]

    wait = rate_limited(state, user)
    if wait:
        status, payload, headers = 429, {"error": "slow down", "limit": f"{RATE_LIMIT}/hour"}, {"retry-after": str(wait)}
    else:
        m = metrics(contributions(), state)
        status, payload, headers = route(method, path, user, issue.get("body") or "", state, prof, m)

    record(state, method, path, status, user, latency)
    save_json(STATE, state)

    gh("POST", f"/repos/{REPO}/issues/{num}/comments", {"body": render_response(status, payload, headers, latency)})
    if headers.get("x-keep-open"):
        try:
            gh("POST", f"/repos/{REPO}/issues/{num}/labels", {"labels": ["hire"]})
        except Exception as e:  # label is nice-to-have
            print("label failed:", e)
    else:
        gh("PATCH", f"/repos/{REPO}/issues/{num}", {"state": "closed", "state_reason": "completed"})
    cmd_build(state)


def cmd_simulate(args: list[str]) -> None:
    method, path = args[0], args[1]
    user = args[args.index("--user") + 1] if "--user" in args else OWNER
    body = args[args.index("--body") + 1] if "--body" in args else ""
    latency = float(args[args.index("--latency") + 1]) if "--latency" in args else 14.0
    state, prof = load_json(STATE, {}), load_json(PROFILE, {})
    m = metrics(contributions(), state)
    wait = rate_limited(state, user)
    if wait:
        status, payload, headers = 429, {"error": "slow down"}, {"retry-after": str(wait)}
    else:
        status, payload, headers = route(method, path, user, body, state, prof, m)
    record(state, method, path, status, user, latency)
    save_json(STATE, state)
    print(render_response(status, payload, headers, latency))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "build"
    {"build": lambda: cmd_build(), "header": cmd_header, "handle": cmd_handle,
     "simulate": lambda: cmd_simulate(sys.argv[2:])}.get(cmd, lambda: sys.exit(__doc__))()
