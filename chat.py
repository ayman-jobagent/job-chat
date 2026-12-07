"""Two-way Telegram front end for the job-digest agent.
Polls Telegram, answers only the owner's chat, keeps settings in the private repo's config.json.
Stays in its lane: job hunting, scoring, CV tailoring, digests. Never applies anywhere."""
import base64, json, os, re, sys, time, urllib.request, urllib.parse, urllib.error, datetime

TOK = os.environ["TELEGRAM_TOKEN"]; OWNER = str(os.environ["OWNER_CHAT_ID"])
PRIV = os.environ["PRIV_REPO"]; PTOK = os.environ["PRIV_TOKEN"]
LLM_TOK = os.environ.get("LLM_API_KEY", ""); MODEL = os.environ.get("LLM_MODEL") or "openai/gpt-oss-120b"
LLM_URL = os.environ.get("LLM_URL") or "https://api.groq.com/openai/v1/chat/completions"
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "270"))
TG = "https://api.telegram.org/bot" + TOK + "/"

def tg(method, **kw):
    data = urllib.parse.urlencode(kw).encode()
    return json.load(urllib.request.urlopen(urllib.request.Request(TG + method, data=data), timeout=kw.get("timeout", 0) + 30))

def gh(method, path, body=None):
    req = urllib.request.Request("https://api.github.com/repos/" + PRIV + "/contents/" + path,
        data=json.dumps(body).encode() if body is not None else None, method=method,
        headers={"Authorization": "Bearer " + PTOK, "Accept": "application/vnd.github+json", "User-Agent": "job-chat"})
    return json.load(urllib.request.urlopen(req, timeout=30))

def read(path, default):
    try:
        r = gh("GET", path)
        return json.loads(base64.b64decode(r["content"]).decode()), r["sha"]
    except urllib.error.HTTPError as e:
        if e.code == 404: return default, None
        raise

def write(path, obj, sha, msg):
    body = {"message": msg, "content": base64.b64encode(json.dumps(obj, indent=1, ensure_ascii=False).encode()).decode()}
    if sha: body["sha"] = sha
    return gh("PUT", path, body)

DEFAULT = {"paused": False, "min_interval_hours": 1, "min_score": 8, "max_picks": 5, "salary_floor_usd": None,
           "roles": [], "keywords": [], "exclude": [], "countries": []}
SCALARS = {"paused": bool, "min_interval_hours": int, "min_score": int, "max_picks": int, "salary_floor_usd": int}
RANGES = {"min_interval_hours": (1, 168), "min_score": (4, 40), "max_picks": (1, 10), "salary_floor_usd": (0, 1000000)}
LISTS = ["roles", "keywords", "exclude", "countries"]

def apply_patch(cfg, patch):
    """Whitelist-only. Returns (new_cfg, list of human-readable changes)."""
    new = json.loads(json.dumps(cfg)); ch = []
    for k, v in (patch.get("set") or {}).items():
        if k not in SCALARS: continue
        if v is None and k == "salary_floor_usd": v2 = None
        elif SCALARS[k] is bool:
            if not isinstance(v, bool): continue
            v2 = v
        else:
            try: v2 = int(v)
            except (TypeError, ValueError): continue
            lo, hi = RANGES[k]
            if not lo <= v2 <= hi: continue
            if k == "salary_floor_usd" and v2 == 0: v2 = None
        if new.get(k) != v2: ch.append(f"{k}: {new.get(k)} -> {v2}"); new[k] = v2
    for op in ("add", "remove"):
        for k, vals in (patch.get(op) or {}).items():
            if k not in LISTS or not isinstance(vals, list): continue
            cur = new.setdefault(k, [])
            for x in vals:
                x = str(x).strip().lower()[:60]
                if not x: continue
                if op == "add" and x not in cur: cur.append(x); ch.append(f"{k}: added '{x}'")
                if op == "remove" and x in cur: cur.remove(x); ch.append(f"{k}: removed '{x}'")
    return new, ch

SYSTEM = """You are the chat side of Ayman's personal job-hunting bot. Your whole job: remote job hunting for him, scoring postings against his profile, tailoring his CV per posting, and sending the Telegram digest. He is a CRM / Salesforce / customer operations / real-estate operations professional in Dubai looking for remote roles.
Rules:
- Stay in that lane. If he asks you to apply anywhere, sign up anywhere, email anyone, or do anything else, say applications and everything else are handled separately by his main assistant, and you only hunt, score, tailor and digest.
- Answer questions about the picks using ONLY the picks list given below. If it is not in the list, say you do not have it.
- Settings you can change (reply with a patch): paused (true/false), min_interval_hours (1 to 168, how often digests may be sent), min_score (4 to 40, higher means stricter), max_picks (1 to 10 per digest), salary_floor_usd (integer or null; postings that state a lower salary are skipped, postings with no salary stay), and lists roles (extra job-title words to accept), keywords (skills that raise score), exclude (title words to skip), countries (extra location words to accept).
- Only change settings when he clearly asks. Never invent a change. Format every reply for a phone: plain text, no markdown symbols, short lines (max about 4 lines unless he asks for more). When listing jobs or items, put each on its own block: title on the first line, then company and score on the next line, then a blank line before the next item. Put each key number on its own line. No dense paragraphs.
- Reply ONLY with JSON: {"reply": "short answer", "patch": {"set": {...}, "add": {"roles": [...]}, "remove": {...}}}. Use "patch": {} when nothing changes. Do not describe changes in the reply text, the system adds a line listing what was actually changed."""

def llm(messages):
    if not LLM_TOK: raise RuntimeError("no LLM key configured")
    body = json.dumps({"model": MODEL, "messages": messages, "temperature": 0.2, "max_completion_tokens": 1500, "reasoning_effort": "low"}).encode()
    req = urllib.request.Request(LLM_URL, data=body,
        headers={"Authorization": "Bearer " + LLM_TOK, "Content-Type": "application/json", "User-Agent": "job-chat/1.0"})
    resp = urllib.request.urlopen(req, timeout=60); raw = resp.read()
    try: r = json.loads(raw)
    except ValueError: raise ValueError(f"bad body status={resp.status} len={len(raw)} head={raw[:150]!r}")
    txt = (r["choices"][0]["message"].get("content") or "").strip()
    m = re.search(r"\{.*\}", txt, re.S)
    if not m: raise ValueError("no json in reply: " + txt[:120])
    return json.loads(m.group(0))

APPLY = re.compile(r"\b(apply|applying|submit (my )?(cv|application)|sign ?up|register me|email (them|the)|send (my )?(cv|application) to)\b", re.I)
APPLY_REPLY = "Applications are handled separately by your main assistant, not by me. I only hunt, score, tailor CVs and send the digest. Want me to change what I look for?"
HELP = ("I find fresh remote jobs, score them, tailor your CV and send the digest here. You can ask about the picks "
        "(\"what was the best one today?\") or change me in plain English: \"pause digests\", \"only 2 digests a day\", "
        "\"add RevOps roles\", \"skip anything with senior in the title\", \"salary floor 4000\", \"allow Egypt\". "
        "\"settings\" shows what I have now. Applications are handled separately by your main assistant.")

def show(cfg):
    return ("Settings now: " + ("PAUSED" if cfg["paused"] else "running") + f", a digest at most every {cfg['min_interval_hours']}h, "
            f"up to {cfg['max_picks']} picks, min score {cfg['min_score']}, salary floor {cfg['salary_floor_usd'] or 'none'}. "
            f"Extra roles: {', '.join(cfg['roles']) or 'none'}. Extra keywords: {', '.join(cfg['keywords']) or 'none'}. "
            f"Excluded words: {', '.join(cfg['exclude']) or 'none'}. Extra countries: {', '.join(cfg['countries']) or 'none'}.")

def handle(text):
    t = text.strip()
    if t.lower() in ("/start", "/help", "help"): return HELP
    cfg, csha = read("config.json", dict(DEFAULT)); cfg = {**DEFAULT, **cfg}
    if t.lower() in ("settings", "/settings", "status", "/status"): return show(cfg)
    if APPLY.search(t): return APPLY_REPLY
    picks, _ = read("picks.json", []); hist, hsha = read("chat_history.json", [])
    picks_txt = "\n".join(f"{p['t']} | {p['title']} | {p['company']} | {p['loc']} | score {p['score']} | fits: {', '.join(p.get('fits', []))} | {p['url']}" for p in picks[-15:]) or "(no picks sent yet)"
    msgs = [{"role": "system", "content": SYSTEM + "\n\nCurrent settings: " + json.dumps(cfg) + "\n\nRecent picks (newest last):\n" + picks_txt}]
    msgs += hist[-8:] + [{"role": "user", "content": t[:1500]}]
    try:
        out = llm(msgs)
    except Exception as e:
        print("llm error", type(e).__name__, str(e)[:200])
        low = t.lower()
        if re.search(r"\b(pause|stop)\b", low): out = {"reply": "", "patch": {"set": {"paused": True}}}
        elif re.search(r"\b(resume|unpause|start)\b", low): out = {"reply": "", "patch": {"set": {"paused": False}}}
        else: return "My language model is not reachable right now, so I can only do pause, resume and settings until it is back. Try again in a few minutes."
    reply = str(out.get("reply") or "").strip()[:1500]
    new, ch = apply_patch(cfg, out.get("patch") or {})
    if ch:
        write("config.json", new, csha, "chat: " + "; ".join(ch)[:150])
        reply = (reply + "\n\n" if reply else "") + "Changed: " + "; ".join(ch) + ". Takes effect on the next hourly run."
    hist += [{"role": "user", "content": t[:500]}, {"role": "assistant", "content": reply[:500]}]
    write("chat_history.json", hist[-10:], hsha, "chat: history")
    return reply or "Done."

def selftest():
    cfg, _ = read("config.json", None); print("priv read ok:", cfg is not None)
    try:
        out = llm([{"role": "system", "content": 'Reply only with JSON {"reply":"pong"}'}, {"role": "user", "content": "ping"}])
        print("llm ok:", out.get("reply"))
    except urllib.error.HTTPError as e: print("llm http error", e.code, e.read()[:300])
    except Exception as e: print("llm error", type(e).__name__, str(e)[:300])
    print("tg ok:", tg("getMe")["ok"])
    for q in ("how many picks do I get per digest?", "apply to the Canonical job for me"):
        try: print("Q:", q, "-> A:", handle(q))
        except Exception as e: print("handle error", type(e).__name__, str(e)[:300])

def main():
    end = time.time() + RUN_SECONDS; offset = None
    while time.time() < end:
        wait = max(1, min(25, int(end - time.time())))
        kw = {"timeout": wait, "allowed_updates": json.dumps(["message"])}
        if offset: kw["offset"] = offset
        try: ups = tg("getUpdates", **kw)["result"]
        except Exception as e: print("poll error", type(e).__name__); time.sleep(3); continue
        for u in ups:
            offset = u["update_id"] + 1
            m = u.get("message") or {}
            if str((m.get("chat") or {}).get("id")) != OWNER or not m.get("text"): continue
            try: r = handle(m["text"])
            except Exception as e:
                print("handler error", type(e).__name__, str(e)[:200]); r = "Something went wrong on my side. Try again in a minute."
            tg("sendMessage", chat_id=OWNER, text=r[:4000])
            print("replied", datetime.datetime.utcnow().isoformat()[:19])
    if offset:
        try: tg("getUpdates", offset=offset, timeout=0)
        except Exception: pass

if os.environ.get("SELFTEST"): selftest()
else: main()
