# language: Python 3, file: tg_to_ig_spam_v2.py, target: Render Web Service
# depends: python-telegram-bot>=21.0, instagrapi>=3.2.26
# Stronger IG group DM spammer: multi-session pool, auto-rotation,
# watchdog restart, per-worker isolated clients, persistent loop.
# Commands: /igsession /setcookies /iggroup /igtext /igspeed /igcount /iggo /igstop /igstatus /ighealth

import json
import os
import random
import threading
import time
import traceback

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

from instagrapi import Client
from instagrapi.exceptions import (
    ChallengeRequired,
    ClientError,
    DirectThreadNotFound,
    LoginRequired,
    PleaseWaitFewMinutes,
    RateLimitError,
)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CONFIG_FILE = "config.json"

cfg = {
    "sessions": [],          # list of dicts: {sessionid, csrftoken, ds_user_id, cookies}
    "group": "",
    "text": "",
    "count": 0,              # 0 = infinite
    "speed": 4,
    "interval": 0.4,
    "rotate_after": 25,      # messages per session before rotate
    "cooldown": 8,           # seconds a session rests before reuse
}

# runtime
stop_evt = threading.Event()
state_lock = threading.Lock()
sent_total = 0
sent_by_session = {}
dead_sessions = set()
session_last_used = {}
client_pool = {}            # sessionid -> Client
health_last_ok = time.time()
main_threads = []


# ----------------------------------------------------------------------------
# dummy HTTP server (Render requires an open port)
# ----------------------------------------------------------------------------
def start_dummy_server():
    import http.server, socketserver
    port = int(os.environ.get("PORT", "10000"))

    class H(http.server.SimpleHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    socketserver.TCPServer.allow_reuse_address = True
    httpd = socketserver.TCPServer(("0.0.0.0", port), H)
    print(f"[*] dummy HTTP on :{port}", flush=True)
    httpd.serve_forever()


# ----------------------------------------------------------------------------
# config
# ----------------------------------------------------------------------------
def save_cfg():
    try:
        with open(CONFIG_FILE, "w") as f:
            json.dump(cfg, f)
    except Exception:
        pass


def load_cfg():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE) as f:
                data = json.load(f)
                cfg.update(data)
        except Exception:
            pass


def parse_cookie_header(raw: str) -> dict:
    out = {}
    for part in raw.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def normalize_session(entry) -> dict:
    """Accepts str sessionid or dict with cookies."""
    if isinstance(entry, str):
        return {
            "sessionid": entry.strip(),
            "csrftoken": "",
            "ds_user_id": entry.split("%3A", 1)[0] if "%3A" in entry else "",
            "cookies": {},
        }
    if isinstance(entry, dict):
        cookies = entry.get("cookies") or {}
        sid = entry.get("sessionid") or cookies.get("sessionid", "")
        return {
            "sessionid": sid,
            "csrftoken": entry.get("csrftoken") or cookies.get("csrftoken", ""),
            "ds_user_id": entry.get("ds_user_id") or cookies.get("ds_user_id", ""),
            "cookies": cookies,
        }
    return {}


# ----------------------------------------------------------------------------
# client pool — one Client per session, isolated
# ----------------------------------------------------------------------------
def build_client(sess: dict) -> Client:
    cl = Client()
    cl.request_timeout = 12
    cl.delay_range = [0.1, 0.3]

    cookies = dict(sess.get("cookies") or {})
    if sess.get("sessionid"):
        cookies.setdefault("sessionid", sess["sessionid"])
    if sess.get("csrftoken"):
        cookies.setdefault("csrftoken", sess["csrftoken"])
    if sess.get("ds_user_id"):
        cookies.setdefault("ds_user_id", sess["ds_user_id"])

    cl.set_settings({
        "cookies": cookies,
        "authorization_data": {
            "sessionid": sess.get("sessionid", ""),
            "ds_user_id": sess.get("ds_user_id", ""),
        },
    })
    return cl


def get_client_for_session(sess: dict) -> Client:
    sid = sess["sessionid"]
    with state_lock:
        cl = client_pool.get(sid)
        if cl is None:
            cl = build_client(sess)
            client_pool[sid] = cl
        return cl


def validate_session(sess: dict) -> bool:
    """Light check — account_info(). Caches client on success."""
    sid = sess["sessionid"]
    if sid in dead_sessions:
        return False
    try:
        cl = get_client_for_session(sess)
        info = cl.account_info()
        if not getattr(info, "pk", None) and not getattr(info, "username", None):
            raise LoginRequired("no account_info")
        with state_lock:
            session_last_used.setdefault(sid, 0)
        return True
    except (LoginRequired, ChallengeRequired) as e:
        print(f"[!] session {sid[:20]}... dead: {e}", flush=True)
        with state_lock:
            dead_sessions.add(sid)
        return False
    except Exception as e:
        print(f"[!] session {sid[:20]}... validate err: {e}", flush=True)
        return False


def pick_session(exclude: set | None = None) -> dict | None:
    """Pick a live session not currently resting, rotate round-robin style."""
    exclude = exclude or set()
    now = time.time()
    with state_lock:
        live = [s for s in cfg["sessions"]
                if s.get("sessionid")
                and s["sessionid"] not in dead_sessions
                and s["sessionid"] not in exclude]
        if not live:
            return None
        # prefer sessions not currently resting (cooldown passed)
        cooled = [s for s in live
                  if now - session_last_used.get(s["sessionid"], 0) >= cfg["cooldown"]]
        pool = cooled or live
        return random.choice(pool)


def mark_session_used(sess: dict):
    with state_lock:
        session_last_used[sess["sessionid"]] = time.time()


def kill_session(sess: dict, reason: str):
    sid = sess["sessionid"]
    with state_lock:
        dead_sessions.add(sid)
        sent_by_session.setdefault(sid, 0)
    print(f"[!] killed session {sid[:20]}... ({reason})", flush=True)


# ----------------------------------------------------------------------------
# thread resolution
# ----------------------------------------------------------------------------
def find_thread(cl: Client, ref: str) -> str:
    ref_l = ref.strip().lower()
    try:
        threads = cl.direct_threads(amount=50)
    except Exception:
        threads = []
    for t in threads:
        title = (getattr(t, "thread_title", "") or "").strip().lower()
        if title == ref_l:
            return t.id
    if ref.lstrip("-").isdigit():
        return ref
    for t in threads:
        title = getattr(t, "thread_title", "") or ""
        if ref_l in title.lower():
            return t.id
    raise DirectThreadNotFound(f"no thread matched '{ref}'")


# ----------------------------------------------------------------------------
# worker — isolated, self-healing
# ----------------------------------------------------------------------------
def worker(wid: int):
    global sent_total, health_last_ok
    err_streak = 0

    while not stop_evt.is_set():
        with state_lock:
            if cfg["count"] and sent_total >= cfg["count"]:
                stop_evt.set()
                break

        sess = pick_session()
        if not sess:
            # every session dead or cooling — wait and retry, do NOT stop
            print(f"[w{wid}] no live session, waiting 5s", flush=True)
            time.sleep(5)
            continue

        try:
            cl = get_client_for_session(sess)
            tid = find_thread(cl, cfg["group"])
            cl.direct_send(cfg["text"], thread_ids=[tid])
            with state_lock:
                sent_total += 1
                sent_by_session[sess["sessionid"]] = sent_by_session.get(sess["sessionid"], 0) + 1
                n = sent_total
                used = sent_by_session[sess["sessionid"]]
                health_last_ok = time.time()
            mark_session_used(sess)
            err_streak = 0
            print(f"[+] w{wid} sent #{n} via {sess['sessionid'][:16]}... ({used})", flush=True)

            if cfg["rotate_after"] and used >= cfg["rotate_after"]:
                kill_session(sess, f"rotate_after={cfg['rotate_after']}")

        except PleaseWaitFewMinutes:
            print(f"[!] w{wid} rate limit on {sess['sessionid'][:16]}...", flush=True)
            kill_session(sess, "rate_limit")
            time.sleep(2)
            continue

        except RateLimitError as e:
            print(f"[!] w{wid} rate error: {e}", flush=True)
            kill_session(sess, "RateLimitError")
            time.sleep(2)
            continue

        except LoginRequired:
            print(f"[!] w{wid} login lost on {sess['sessionid'][:16]}...", flush=True)
            kill_session(sess, "LoginRequired")
            continue

        except ChallengeRequired:
            print(f"[!] w{wid} challenge on {sess['sessionid'][:16]}...", flush=True)
            kill_session(sess, "ChallengeRequired")
            continue

        except DirectThreadNotFound:
            print(f"[x] w{wid} thread gone — sleeping 10s (not stopping)", flush=True)
            time.sleep(10)
            continue

        except ClientError as e:
            msg = str(e).lower()
            print(f"[!] w{wid} client err: {e}", flush=True)
            if "login" in msg or "session" in msg or "logged out" in msg:
                kill_session(sess, "client-login")
            else:
                err_streak += 1
                if err_streak >= 5:
                    kill_session(sess, "client-err-streak")
                    err_streak = 0
            continue

        except Exception as e:
            print(f"[!] w{wid} generic: {e}", flush=True)
            traceback.print_exc()
            err_streak += 1
            if err_streak >= 5:
                kill_session(sess, "generic-streak")
                err_streak = 0
            time.sleep(1)
            continue

        time.sleep(cfg["interval"] + random.uniform(0, 0.25))


# ----------------------------------------------------------------------------
# watchdog — restarts workers if stall detected
# ----------------------------------------------------------------------------
def watchdog():
    global main_threads, health_last_ok
    while not stop_evt.is_set():
        time.sleep(15)
        if stop_evt.is_set():
            break
        with state_lock:
            alive = [t for t in main_threads if t.is_alive()]
            last_ok = health_last_ok
        # if 45s passed with zero sends and workers still alive, that's fine — worker retries
        # but if all workers died, respawn
        if len(alive) < cfg["speed"]:
            need = cfg["speed"] - len(alive)
            for _ in range(need):
                t = threading.Thread(target=worker, args=(len(main_threads),), daemon=True)
                t.start()
                with state_lock:
                    main_threads.append(t)
                print(f"[wd] respawned worker ({len(main_threads)} total)", flush=True)


# ----------------------------------------------------------------------------
# command handlers
# ----------------------------------------------------------------------------
async def c_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "commands:\n"
        "/setcookies <cookie header>\n"
        "/igsession <sessionid>\n"
        "/igaddsession <sessionid> — add to pool\n"
        "/igsessions — list pool\n"
        "/igclearsessions — wipe pool\n"
        "/iggroup <name_or_id>\n"
        "/igtext <text>\n"
        "/igspeed <workers> <interval>\n"
        "/igcount <n> (0=infinite)\n"
        "/iggo\n"
        "/igstop\n"
        "/igstatus\n"
        "/ighealth"
    )


async def c_igaddsession(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        await update.message.reply_text("usage: /igaddsession <sessionid>")
        return
    raw = " ".join(ctx.args)
    # allow "sessionid; csrftoken=...; ds_user_id=..." OR bare sessionid
    if ";" in raw or "sessionid=" in raw:
        cookies = parse_cookie_header(raw)
        if "sessionid" not in cookies:
            await update.message.reply_text("no sessionid in header")
            return
        sess = normalize_session({"cookies": cookies})
    else:
        sess = normalize_session(raw)
    if not sess or not sess.get("sessionid"):
        await update.message.reply_text("bad session")
        return
    with state_lock:
        if any(s["sessionid"] == sess["sessionid"] for s in cfg["sessions"]):
            await update.message.reply_text("already in pool")
            return
        cfg["sessions"].append(sess)
        dead_sessions.discard(sess["sessionid"])
    save_cfg()
    await update.message.reply_text(f"added. pool size: {len(cfg['sessions'])}")


async def c_igsessions(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    with state_lock:
        n = len(cfg["sessions"])
        dead = len(dead_sessions)
        lines = [f"pool: {n} | dead: {dead}"]
        for i, s in enumerate(cfg["sessions"][:20]):
            sid = s["sessionid"]
            tag = "DEAD" if sid in dead_sessions else "ok"
            cnt = sent_by_session.get(sid, 0)
            lines.append(f"{i}: ...{sid[-14:]} [{tag}] sent={cnt}")
    await update.message.reply_text("\n".join(lines))


async def c_igclearsessions(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    with state_lock:
        cfg["sessions"] = []
        dead_sessions.clear()
        sent_by_session.clear()
        client_pool.clear()
    save_cfg()
    await update.message.reply_text("pool wiped")


async def c_igsession(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Backward-compat: sets single session and clears pool -> replaced by pool of 1."""
    if not ctx.args:
        await update.message.reply_text("usage: /igsession <sessionid>")
        return
    sess = normalize_session(ctx.args[0])
    with state_lock:
        cfg["sessions"] = [sess]
        dead_sessions.clear()
        client_pool.clear()
    save_cfg()
    await update.message.reply_text("sessionid stored (pool=1)")


async def c_setcookies(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    raw = " ".join(ctx.args) if ctx.args else ""
    if not raw:
        await update.message.reply_text("usage: /setcookies <header>")
        return
    cookies = parse_cookie_header(raw)
    if "sessionid" not in cookies:
        await update.message.reply_text("no sessionid in cookies")
        return
    sess = normalize_session({"cookies": cookies})
    with state_lock:
        cfg["sessions"] = [sess]
        dead_sessions.clear()
        client_pool.clear()
    save_cfg()
    await update.message.reply_text(f"cookies stored: {', '.join(cookies.keys())} (pool=1)")


async def c_iggroup(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        await update.message.reply_text("usage: /iggroup <name_or_id>")
        return
    cfg["group"] = " ".join(ctx.args)
    save_cfg()
    await update.message.reply_text(f"group: {cfg['group']}")


async def c_igtext(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        await update.message.reply_text("usage: /igtext <text>")
        return
    cfg["text"] = " ".join(ctx.args)
    save_cfg()
    await update.message.reply_text(f"text set: {cfg['text'][:60]}")


async def c_igcount(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args or not ctx.args[0].isdigit():
        await update.message.reply_text("usage: /igcount <n>")
        return
    cfg["count"] = int(ctx.args[0])
    save_cfg()
    await update.message.reply_text(f"count: {'inf' if cfg['count'] == 0 else cfg['count']}")


async def c_igspeed(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if len(ctx.args) < 2:
        await update.message.reply_text("usage: /igspeed <workers> <interval>")
        return
    try:
        cfg["speed"] = max(1, int(ctx.args[0]))
        cfg["interval"] = max(0.05, float(ctx.args[1]))
    except ValueError:
        await update.message.reply_text("bad numbers")
        return
    save_cfg()
    await update.message.reply_text(f"speed: {cfg['speed']} workers @ {cfg['interval']}s")


async def c_igstatus(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    with state_lock:
        n = len(cfg["sessions"])
        dead = len(dead_sessions)
        alive = sum(1 for t in main_threads if t.is_alive())
    stall = time.time() - health_last_ok
    await update.message.reply_text(
        f"group: {cfg['group']}\n"
        f"text: {cfg['text'][:40]}\n"
        f"count: {'inf' if cfg['count'] == 0 else cfg['count']} sent: {sent_total}\n"
        f"speed: {cfg['speed']}w @ {cfg['interval']}s\n"
        f"sessions: {n} (dead {dead}) | workers alive: {alive}\n"
        f"last ok: {int(stall)}s ago"
    )


async def c_ighealth(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    with state_lock:
        total = len(cfg["sessions"])
        dead = len(dead_sessions)
        ok = total - dead
    stall = int(time.time() - health_last_ok)
    await update.message.reply_text(
        f"health: {ok}/{total} live sessions | stall {stall}s | sent {sent_total}"
    )


async def c_iggo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    global sent_total, main_threads, health_last_ok
    if not cfg["sessions"]:
        await update.message.reply_text("need /igsession or /igaddsession")
        return
    if not cfg.get("group") or not cfg.get("text"):
        await update.message.reply_text("need /iggroup and /igtext")
        return

    await update.message.reply_text("validating sessions...")
    live = []
    for s in cfg["sessions"]:
        if validate_session(s):
            live.append(s)
    if not live:
        await update.message.reply_text("all sessions dead — /igaddsession new ones")
        return

    sent_total = 0
    health_last_ok = time.time()
    stop_evt.clear()
    with state_lock:
        main_threads = []
    await update.message.reply_text(f"{len(live)}/{len(cfg['sessions'])} sessions live. starting {cfg['speed']} workers...")

    for i in range(cfg["speed"]):
        t = threading.Thread(target=worker, args=(i,), daemon=True)
        t.start()
        with state_lock:
            main_threads.append(t)

    threading.Thread(target=watchdog, daemon=True).start()

    await update.message.reply_text(
        f"GO. {cfg['speed']} workers @ {cfg['interval']}s | rotate after {cfg['rotate_after']} msgs | pool {len(live)}"
    )


async def c_igstop(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    stop_evt.set()
    await update.message.reply_text(f"stopped. sent: {sent_total}")


def main():
    if not BOT_TOKEN:
        print("set BOT_TOKEN env var")
        return
    load_cfg()
    threading.Thread(target=start_dummy_server, daemon=True).start()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", c_start))
    app.add_handler(CommandHandler("setcookies", c_setcookies))
    app.add_handler(CommandHandler("igsession", c_igsession))
    app.add_handler(CommandHandler("igaddsession", c_igaddsession))
    app.add_handler(CommandHandler("igsessions", c_igsessions))
    app.add_handler(CommandHandler("igclearsessions", c_igclearsessions))
    app.add_handler(CommandHandler("iggroup", c_iggroup))
    app.add_handler(CommandHandler("igtext", c_igtext))
    app.add_handler(CommandHandler("igcount", c_igcount))
    app.add_handler(CommandHandler("igspeed", c_igspeed))
    app.add_handler(CommandHandler("igstatus", c_igstatus))
    app.add_handler(CommandHandler("ighealth", c_ighealth))
    app.add_handler(CommandHandler("iggo", c_iggo))
    app.add_handler(CommandHandler("igstop", c_igstop))

    print("[*] spam bot v2 up", flush=True)
    app.run_polling()


if __name__ == "__main__":
    main()
