# language: Python 3, file: tg_to_ig_spam.py, target: Render Web Service
# depends: python-telegram-bot>=21.0, instagrapi>=3.2.26
# Telegram control for Instagram group DM spam. Multi-owner allowed via OWNER_ID comma list.

import os
import threading
import time
import random

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

from instagrapi import Client
from instagrapi.exceptions import (
    ChallengeRequired,
    ClientError,
    DirectThreadNotFound,
    LoginRequired,
    PleaseWaitFewMinutes,
)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
OWNER_IDS = [int(x.strip()) for x in os.environ.get("OWNER_ID", "0").split(",") if x.strip()]

st = {
    "ig_user": "",
    "ig_pass": "",
    "sessionid": "",
    "cookies": {},
    "thread": None,
    "text": "",
    "count": 0,
    "speed": 5,
    "interval": 0.2,
    "running": False,
    "sent": 0,
}

stop_evt = threading.Event()


def owner_only(fn):
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id not in OWNER_IDS:
            await update.message.reply_text("not yours.")
            return
        return await fn(update, ctx)
    return wrapper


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


def make_client():
    return Client()


def ig_worker(client: Client, thread_id: str, text: str, wid: int, interval: float):
    while not stop_evt.is_set():
        if st["count"] and st["sent"] >= st["count"]:
            stop_evt.set()
            break
        try:
            client.direct_send(text, thread_ids=[thread_id])
            st["sent"] += 1
            print(f"[+] w{wid} sent #{st['sent']}", flush=True)
        except PleaseWaitFewMinutes:
            print(f"[!] w{wid} rate-limited — backing off 5s", flush=True)
            time.sleep(5)
            continue
        except DirectThreadNotFound:
            print(f"[x] w{wid} thread gone — sleeping 10s, not stopping", flush=True)
            time.sleep(10)
            continue
        except (LoginRequired, ClientError) as e:
            print(f"[x] w{wid} fail: {e}", flush=True)
            time.sleep(2)
            continue
        time.sleep(interval + random.uniform(0, 0.05))


def find_thread(client: Client, ref: str) -> str:
    if ref.lstrip("-").isdigit():
        return ref
    for t in client.direct_threads(amount=30):
        title = getattr(t, "thread_title", "") or ""
        if ref.lower() in title.lower():
            return t.id
    raise DirectThreadNotFound(f"no thread matched '{ref}'")


@owner_only
async def c_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "commands:\n"
        "/igcookies <cookie header string>\n"
        "/igsession <sessionid>\n"
        "/iglogin <username> <password>\n"
        "/iggroup <group_name_or_thread_id>\n"
        "/igtext <text>\n"
        "/igcount <n>   (0 = infinite)\n"
        "/igspeed <workers> <interval_sec>\n"
        "/iggo\n"
        "/igstop\n"
        "/igstatus"
    )


@owner_only
async def c_igcookies(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        await update.message.reply_text("usage: /igcookies <cookie header string>")
        return
    raw = " ".join(ctx.args)
    cookies = {}
    for part in raw.split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            cookies[k.strip()] = v.strip()
    if "sessionid" not in cookies:
        await update.message.reply_text("no sessionid in cookies")
        return
    st["cookies"] = cookies
    await update.message.reply_text(f"cookies stored: {', '.join(cookies.keys())}")


@owner_only
async def c_iglogin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if len(ctx.args) < 2:
        await update.message.reply_text("usage: /iglogin <username> <password>")
        return
    st["ig_user"], st["ig_pass"] = ctx.args[0], ctx.args[1]
    await update.message.reply_text(f"IG creds stored for @{st['ig_user']} (hit /iggo)")


@owner_only
async def c_igsession(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        await update.message.reply_text("usage: /igsession <sessionid>")
        return
    st["sessionid"] = ctx.args[0]
    await update.message.reply_text("sessionid stored. hit /iggo")


@owner_only
async def c_iggroup(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        await update.message.reply_text("usage: /iggroup <name_or_id>")
        return
    st["thread"] = " ".join(ctx.args)
    await update.message.reply_text(f"group: {st['thread']}", parse_mode=None)


@owner_only
async def c_igtext(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        await update.message.reply_text("usage: /igtext <text>")
        return
    st["text"] = " ".join(ctx.args)
    await update.message.reply_text(f"text set: {st['text'][:60]}", parse_mode=None)


@owner_only
async def c_igcount(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args or not ctx.args[0].isdigit():
        await update.message.reply_text("usage: /igcount <n> (0 = infinite)")
        return
    st["count"] = int(ctx.args[0])
    await update.message.reply_text(f"count: {'inf' if st['count'] == 0 else st['count']}")


@owner_only
async def c_igspeed(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if len(ctx.args) < 2:
        await update.message.reply_text("usage: /igspeed <workers> <interval_sec>")
        return
    try:
        st["speed"] = max(1, int(ctx.args[0]))
        st["interval"] = max(0.05, float(ctx.args[1]))
    except ValueError:
        await update.message.reply_text("bad numbers.")
        return
    await update.message.reply_text(
        f"speed: {st['speed']} workers @ {st['interval']}s (~{st['speed'] / st['interval']:.1f} msg/s)"
    )


@owner_only
async def c_igstatus(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"user: @{st['ig_user']}\n"
        f"cookies: {', '.join(st['cookies'].keys()) if st['cookies'] else 'none'}\n"
        f"group: {st['thread']}\n"
        f"text: {st['text'][:50]}\n"
        f"count: {'inf' if st['count'] == 0 else st['count']} sent: {st['sent']}\n"
        f"speed: {st['speed']}w @ {st['interval']}s\n"
        f"running: {st['running']}",
        parse_mode=None,
    )


@owner_only
async def c_iggo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if st["running"]:
        await update.message.reply_text("already running. /igstop first.")
        return
    if not (st["cookies"] or st["sessionid"] or (st["ig_user"] and st["ig_pass"])):
        await update.message.reply_text("need /igcookies, /igsession or /iglogin first.")
        return
    if not (st["thread"] and st["text"]):
        await update.message.reply_text("need /iggroup and /igtext first.")
        return

    await update.message.reply_text("logging into IG...")
    cl = make_client()
    try:
        if st["cookies"]:
            sid = st["cookies"].get("sessionid", "")
            uid = st["cookies"].get("ds_user_id", "")
            cl.set_settings({
                "cookies": st["cookies"],
                "authorization_data": {"sessionid": sid, "ds_user_id": uid},
            })
            cl.account_info()
            print("[*] logged in via cookies", flush=True)
        elif st["sessionid"]:
            cl.login_by_sessionid(st["sessionid"])
            print("[*] logged in via sessionid", flush=True)
        else:
            cl.login(st["ig_user"], st["ig_pass"])
            print("[*] logged in via user/pass", flush=True)
    except ChallengeRequired:
        await update.message.reply_text("IG challenge required — approve in IG app, then /iggo again")
        return
    except Exception as e:
        await update.message.reply_text(f"login failed: {e}")
        return

    try:
        tid = find_thread(cl, st["thread"])
    except Exception as e:
        await update.message.reply_text(f"thread error: {e}")
        return

    st["thread"] = tid
    st["running"] = True
    st["sent"] = 0
    stop_evt.clear()

    settings = cl.get_settings()
    clients = [cl]
    for _ in range(st["speed"] - 1):
        c = make_client()
        c.set_settings(settings)
        clients.append(c)

    threads = []
    for i, c in enumerate(clients):
        t = threading.Thread(target=ig_worker, args=(c, tid, st["text"], i, st["interval"]), daemon=True)
        t.start()
        threads.append(t)

    await update.message.reply_text(
        f"GO. thread {tid}, {st['speed']} workers @ {st['interval']}s (~{st['speed'] / st['interval']:.1f} msg/s)",
        parse_mode=None,
    )


@owner_only
async def c_igstop(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    stop_evt.set()
    st["running"] = False
    await update.message.reply_text(f"stopped. sent: {st['sent']}")


def main():
    if not BOT_TOKEN or not OWNER_IDS:
        print("set BOT_TOKEN and OWNER_ID env vars")
        return

    threading.Thread(target=start_dummy_server, daemon=True).start()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", c_start))
    app.add_handler(CommandHandler("igcookies", c_igcookies))
    app.add_handler(CommandHandler("iglogin", c_iglogin))
    app.add_handler(CommandHandler("igsession", c_igsession))
    app.add_handler(CommandHandler("iggroup", c_iggroup))
    app.add_handler(CommandHandler("igtext", c_igtext))
    app.add_handler(CommandHandler("igcount", c_igcount))
    app.add_handler(CommandHandler("igspeed", c_igspeed))
    app.add_handler(CommandHandler("igstatus", c_igstatus))
    app.add_handler(CommandHandler("iggo", c_iggo))
    app.add_handler(CommandHandler("igstop", c_igstop))

    print(f"[*] telegram control bot up. owners: {OWNER_IDS}", flush=True)
    app.run_polling()


if __name__ == "__main__":
    main()
