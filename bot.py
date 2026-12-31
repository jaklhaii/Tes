# language: Python 3.11, file: bot.py
# v29 (Myanmar): 
# - ဖုန်းနံပါတ်ကို ပထမဆုံးတစ်ခါပဲမေးမယ်။ account_map မှာ သိမ်းပြီးရင် နောက်ပိုင်း ပြန်မမေးဘူး။
# - 2s pause မရှိ။ T-0.000 မှာ win → add_score → sync ဆက်တိုက်။
# - T-5min prep မှာ session warm လုပ်ထားပြီး T-0 မှာ reuse လုပ်တယ်။
# - စာတွေအကုန် မြန်မာလို။

import asyncio
import base64
import gzip
import hashlib
import hmac
import json
import os
import re
import secrets as _secrets
import socket
import string
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from zoneinfo import ZoneInfo

import aiohttp
import httpx
import requests
from telegram import Update, BotCommand, BotCommandScopeChat
from telegram.ext import (Application, CommandHandler, MessageHandler,
                          ContextTypes, filters)

BOT_VERSION = "v29"
API_BASE = "https://game-marble-api.jarvis.com.vn"
GATEWAY = "https://game-marble-gateway.jarvis.com.vn"
GAME_HOST = "https://game-marble.jarvis.com.vn"
BUILD_DIR = f"{GAME_HOST}/Build"
BUILD_VER = "2026122401"

BOT_TOKEN = (os.environ.get("TG_BOT_TOKEN") or "").strip() or "9103312746:AAFlhLAKBERTUJbGRGdWM85eOSOGToiclDM"
PHONE_DEFAULT = (os.environ.get("MJ_PHONE") or "").strip() or "09660377241"
USERNAME_DEFAULT = (os.environ.get("MJ_USERNAME") or "").strip() or "Mîñ Khâñt"
DEFAULT_TOTAL = int((os.environ.get("MJ_TOTAL") or "").strip() or "60000000")

MAX_LEVEL = 80
SCORE_LEVEL = 80
DEFAULT_EVENT_ID = 121
SECRET_OFFSET = 29008093
SECRET_LEN = 78
CACHE_FILE = Path.home() / ".marble_secret.json"
ACCOUNT_MAP_FILE = Path.home() / ".marble_account_map.json"
SCHED_FILE = Path.home() / ".marble_schedule.json"
SECRET: str | None = None
TIMEOUT = aiohttp.ClientTimeout(total=60, connect=15, sock_read=45)
user_state: dict[int, dict] = {}

LEVEL_TIMEOUT = 60.0
MAX_WIN_RETRIES = 20
L80_RETRY_BACKOFF = 1.5
L80_RETRY_MAX = 5.0
POST_L80_PAUSE = 0.0       # မရှိ
L80_COOLDOWN = 0.0         # မရှိ

YANGON = ZoneInfo("Asia/Yangon")
PREP_SECONDS_BEFORE = 300   # T-5min prep
FIRE_LEAD_MS = 0            # 0ms lead


def log(msg: str):
    print(msg, flush=True)


def _parse_wait_seconds(msg: str) -> float | None:
    if not msg: return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:s|sec|second|seconds|m|min|minute|minutes)\b",
                  msg.lower())
    if not m: return None
    try:
        val = float(m.group(1))
        tail = msg.lower()[m.end():m.end() + 8]
        if tail.startswith("m") and not tail.startswith("ms"):
            val *= 60
        return val
    except Exception:
        return None


async def sleep_until(ts: float):
    """Exact wake-up — asyncio.sleep ကို သုံးပြီး နောက်ဆုံး 20ms ကို spin လုပ်တယ်။"""
    while True:
        now = time.time()
        rem = ts - now
        if rem <= 0:
            return
        if rem > 0.05:
            await asyncio.sleep(rem - 0.02)
        else:
            await asyncio.sleep(0)


# ================= Scheduler state =================

class SchedState:
    def __init__(self):
        self.task: asyncio.Task | None = None
        self.uid: int | None = None
        self.next_fire_utc: float | None = None
        self.armed = False

SCHED = SchedState()


def load_sched_file() -> dict:
    if SCHED_FILE.exists():
        try: return json.loads(SCHED_FILE.read_text())
        except Exception: return {}
    return {}


def save_sched_file(data: dict):
    try: SCHED_FILE.write_text(json.dumps(data, indent=2))
    except Exception as e: log(f"[!] sched save: {e}")


def next_yangon_midnight_utc() -> float:
    now_y = datetime.now(YANGON)
    next_midnight_y = (now_y + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    return next_midnight_y.astimezone(timezone.utc).timestamp()


def yangon_str(ts: float) -> str:
    return datetime.fromtimestamp(ts, YANGON).strftime("%Y-%m-%d %H:%M:%S %Z")


# ================= Commands (keyboard menu, Burmese) =================

CMDS_INPUT = [
    BotCommand("start", "စတင်ရန်"),
    BotCommand("menu", "အခြေအနေ"),
    BotCommand("turns", "အလှည့်များ"),
    BotCommand("list", "အကောင့်များ"),
    BotCommand("howurl", "URL ရယူနည်း"),
    BotCommand("diag", "စစ်ဆေးရန်"),
    BotCommand("total", "အမှတ်သတ်မှတ်"),
    BotCommand("help", "အကူအညီ"),
]
CMDS_RESOLVING = [BotCommand("menu", "အခြေအနေ")]
CMDS_READY = [
    BotCommand("play", "▶ L80 ကစားရန်"),
    BotCommand("schedule", "⏰ 00:00 အလိုအလျောက်"),
    BotCommand("unschedule", "အလိုအလျောက်ဖျက်ရန်"),
    BotCommand("schedinfo", "နောက်အချိန်"),
    BotCommand("turns", "အလှည့်များ"),
    BotCommand("total", "အမှတ်သတ်မှတ်"),
    BotCommand("list", "အကောင့်များ"),
    BotCommand("menu", "အခြေအနေ"),
    BotCommand("help", "အကူအညီ"),
]
CMDS_PHONE = [
    BotCommand("cancel", "ဖုန်းမေးခြင်းဖျက်ရန်"),
    BotCommand("menu", "အခြေအနေ"),
]


def cmds_for_stage(stage: str):
    if stage == "ready": return CMDS_READY
    if stage == "need_phone": return CMDS_PHONE
    if stage == "resolving": return CMDS_RESOLVING
    return CMDS_INPUT


async def _apply_stage_commands(bot, uid: int, stage: str):
    try:
        await bot.set_my_commands(cmds_for_stage(stage),
                                  scope=BotCommandScopeChat(chat_id=uid))
    except Exception as e:
        log(f"[!] set_my_commands({uid},{stage}): {type(e).__name__}: {e}")


def get_state(uid: int) -> dict:
    return user_state.setdefault(uid, {
        "stage": "need_input", "token": None, "sub": None,
        "username_raw": None, "username_mojibake": None,
        "phone": None, "input_type": None,
        "jwt": None, "user_id": None, "username": None,
        "game_phone": None,
        "access_token": None, "msisdn": None, "lang": "en",
        "game_url": None, "turns": None,
        "phone_attempts": 0,
        "total": DEFAULT_TOTAL,
        "_sched_session": None,
    })


# ================= Progress =================

class Progress:
    def __init__(self, msg):
        self.msg = msg
        self.last_pct = -100
        self.last_text = ""
        self.last_send_time = 0.0

    async def cb(self, pct: int, text: str):
        now = time.time()
        should = (
            pct - self.last_pct >= 3
            or pct == 100
            or (text != self.last_text and pct % 5 == 0)
        )
        if should and (now - self.last_send_time) >= 1.5:
            self.last_pct = pct
            self.last_text = text
            self.last_send_time = now
            try: await self.msg.edit_text(f"[{pct}%] {text}")
            except Exception as e:
                if "not modified" not in str(e).lower():
                    log(f"[!] progress edit failed: {type(e).__name__}: {e}")


# ================= Account map =================

def load_account_map() -> dict:
    if ACCOUNT_MAP_FILE.exists():
        try: return json.loads(ACCOUNT_MAP_FILE.read_text())
        except Exception: return {}
    return {}


def save_account_map(m: dict):
    try: ACCOUNT_MAP_FILE.write_text(json.dumps(m, indent=2))
    except Exception as e: log(f"[!] save: {e}")


# ================= Token helpers =================

def _jwt_claims(token: str) -> dict | None:
    try:
        parts = token.split(".")
        if len(parts) != 3: return None
        p = parts[1]; p += "=" * (-len(p) % 4)
        return json.loads(base64.urlsafe_b64decode(p))
    except Exception: return None


def _is_jwt(text: str) -> bool:
    parts = text.split(".")
    return len(parts) == 3 and all(len(p) > 0 for p in parts)


def _is_game_jwt(token: str) -> bool:
    claims = _jwt_claims(token) or {}
    return "user_id" in claims and "azp" not in claims


def to_mojibake(s: str) -> str:
    if not s: return ""
    try: return s.encode("utf-8").decode("latin-1")
    except Exception: return s


def _clean_input(text: str) -> str:
    for ch in ("\u200b", "\u200c", "\u200d", "\ufeff", "\u2060", "\xa0"):
        text = text.replace(ch, "")
    return text.strip()


def parse_game_url(text: str) -> dict | None:
    if not text or not isinstance(text, str): return None
    if "game-marble.jarvis.com.vn/myid" not in text: return None
    parsed = urlparse(text.strip())
    qs = parse_qs(parsed.query)
    if "access_token" not in qs: return None
    return {
        "msisdn": qs.get("msisdn", [PHONE_DEFAULT])[0],
        "access_token": qs["access_token"][0],
        "username": qs.get("username", [USERNAME_DEFAULT])[0],
        "lang": qs.get("lang", ["en"])[0],
        "game_url": text.strip(),
    }


# ================= Secret extraction =================

def _is_valid_secret(s: str) -> bool:
    return isinstance(s, str) and len(s) == SECRET_LEN and re.fullmatch(r"[a-z0-9]{78}", s) is not None


async def _download_one_file(url: str, dest: Path, label: str,
                              pct_start: int, pct_end: int,
                              progress_cb=None, max_retries: int = 4) -> bool:
    last_err = None
    for attempt in range(max_retries):
        try:
            existing = dest.stat().st_size if dest.exists() else 0
            hdrs = {}
            if existing > 0: hdrs["Range"] = f"bytes={existing}-"
            timeout = httpx.Timeout(connect=20, read=120, write=30, pool=20)
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                async with client.stream("GET", url, headers=hdrs) as r:
                    if r.status_code not in (200, 206):
                        raise RuntimeError(f"HTTP {r.status_code}")
                    cl = int(r.headers.get("content-length", 0) or 0)
                    total = (cl + existing) if r.status_code == 206 else cl
                    mode = "ab" if r.status_code == 206 else "wb"
                    downloaded = existing
                    last_sent = -1
                    with open(dest, mode) as f:
                        async for chunk in r.aiter_bytes(chunk_size=131072):
                            if not chunk: continue
                            f.write(chunk)
                            downloaded += len(chunk)
                            if total and progress_cb:
                                dl_pct = min(1.0, downloaded / total)
                                cur = pct_start + int((pct_end - pct_start) * dl_pct)
                                if cur - last_sent >= 2:
                                    last_sent = cur
                                    try: await progress_cb(cur, f"ဒေါင်းလုဒ် {label} {int(dl_pct*100)}%")
                                    except Exception: pass
                    if total and downloaded < total:
                        log(f"[!] {label}: {downloaded}/{total} — ထပ်စမ်း {attempt+1}/{max_retries}")
                        await asyncio.sleep(2); continue
                    if progress_cb:
                        try: await progress_cb(pct_end, f"ဒေါင်းလုဒ် {label} 100%")
                        except Exception: pass
                    return True
        except httpx.TimeoutException as e:
            last_err = e
            log(f"[!] {label} timeout {attempt+1}: {e}")
            if attempt < max_retries - 1: await asyncio.sleep(2)
        except Exception as e:
            last_err = e
            log(f"[!] {label} {attempt+1}: {type(e).__name__}: {e}")
            if attempt < max_retries - 1: await asyncio.sleep(2)
    log(f"[!] {label} နောက်ဆုံးအမှား: {last_err}")
    return False


async def _download_build_files_async(progress_cb=None):
    tmp = Path(tempfile.mkdtemp(prefix="mj_build_"))
    paths = {}
    files = [("BuildFolder.data.gz", "data", 5, 22),
             ("BuildFolder.wasm.gz", "wasm", 22, 40)]
    for name, label, pct_start, pct_end in files:
        url = f"{BUILD_DIR}/{name}?v={BUILD_VER}"
        dest = tmp / name
        if progress_cb:
            try: await progress_cb(pct_start, f"ဒေါင်းလုဒ် {label} (စတင်)")
            except Exception: pass
        ok = await _download_one_file(url, dest, label, pct_start, pct_end,
                                       progress_cb, max_retries=4)
        if not ok: raise RuntimeError(f"{label} ဒေါင်းလုဒ် မရပါ")
        raw = dest.read_bytes()
        try: raw = gzip.decompress(raw)
        except gzip.BadGzipFile: pass
        out = tmp / name.replace(".gz", "")
        out.write_bytes(raw)
        paths[name] = out
    return paths["BuildFolder.data.gz"], paths["BuildFolder.wasm.gz"]


def _extract_secret_candidates(data_path, wasm_path):
    raw = data_path.read_bytes()
    cands = []
    if len(raw) > SECRET_OFFSET + SECRET_LEN:
        chunk = raw[SECRET_OFFSET:SECRET_OFFSET + SECRET_LEN]
        if re.fullmatch(rb"[a-z0-9]{78}", chunk): cands.append(chunk.decode())
    for m in re.finditer(rb"(?<![A-Za-z0-9])[a-z0-9]{78}(?![A-Za-z0-9])", raw):
        s = m.group(0).decode()
        if s not in cands: cands.append(s)
    wraw = wasm_path.read_bytes()
    for m in re.finditer(rb"(?<![A-Za-z0-9])[A-Za-z0-9]{78}(?![A-Za-z0-9])", wraw):
        s = m.group(0).decode()
        if s not in cands: cands.append(s)
    return cands


def _fresh_nonce():
    return "".join(_secrets.choice(string.ascii_letters + string.digits) for _ in range(100))


def _sign_payload(secret, payload):
    payload["timestamp"] = int(time.time())
    payload["nonce"] = _fresh_nonce()
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    sig = hmac.new(secret.strip().encode("utf-8"), body, hashlib.sha256).hexdigest()
    return body, sig


# ================= Gateway =================

async def gateway_call(myid_token: str, phone: str, username_moji: str) -> dict:
    result = {"status": None, "location": "", "body_preview": "",
              "game_url": None, "game_access_token": None,
              "error": None, "method": None, "timing_ms": None}
    headers = {
        "Host": "game-marble-gateway.jarvis.com.vn",
        "User-Agent": ("Mozilla/5.0 (Linux; Android 11; TECNO KG5k Build/RP1A.201005.001; wv) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/159.0.8154.107 "
                       "Mobile Safari/537.36"),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "phone-number": phone, "access-token": myid_token,
        "avatar": "", "lang": "en", "username": username_moji,
        "x-requested-with": "com.mytel.myid",
        "sec-fetch-site": "none", "sec-fetch-mode": "navigate",
        "sec-fetch-user": "?1", "sec-fetch-dest": "document",
        "accept-language": "en,en-US;q=0.9,my-MM;q=0.8,my;q=0.7",
    }
    url = (f"{GATEWAY}/mytel/auto-login?uuid=9a8f559f0e6ca3eb401f5737600650ef"
           f"&mcuid=a898093191f4dbeb8231ad4130265c9e&mcapp=myid")
    t0 = time.time()
    try:
        def _do_req():
            return requests.Session().get(url, headers=headers,
                                          allow_redirects=False, timeout=15)
        resp = await asyncio.to_thread(_do_req)
        result["method"] = "requests-session"
        result["timing_ms"] = int((time.time() - t0) * 1000)
        result["status"] = resp.status_code
        result["location"] = resp.headers.get("Location", "")
        result["body_preview"] = resp.text[:500]
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
        result["timing_ms"] = int((time.time() - t0) * 1000)
        return result
    for cand in (result["location"], result["body_preview"]):
        if not cand or "access_token=" not in cand: continue
        if "game-marble.jarvis.com.vn/myid" in cand:
            result["game_url"] = cand
            parsed = parse_qs(urlparse(cand).query)
            if "access_token" in parsed:
                result["game_access_token"] = parsed["access_token"][0]
            break
        q = urlparse(cand).query if "?" in cand else cand.split("?", 1)[-1]
        parsed = parse_qs(q)
        if "access_token" in parsed:
            result["game_access_token"] = parsed["access_token"][0]
            result["game_url"] = (f"{GAME_HOST}/myid?msisdn={phone}"
                                  f"&access_token={result['game_access_token']}"
                                  f"&avatar=&username=&lang=en")
            break
    return result


# ================= API =================

async def login_zero_sig(session, access_token, msisdn, username, lang):
    payload = {"msisdn": msisdn, "username": username, "fromMps": True,
               "accessToken": access_token, "avatarUrl": "", "lang": lang}
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "X-Signature": "0" * 64}
    async with session.post(API_BASE + "/api/auth/login", data=body, headers=headers) as r:
        data = await r.json()
    res = data.get("result") or {}
    jwt = res.get("token")
    if not jwt: raise RuntimeError(f"Login မရပါ: {data.get('message', '?')}")
    return jwt, res.get("userId"), res.get("username") or msisdn, res


async def get_wallet(session, jwt, user_id, username):
    url = f"{API_BASE}/api/user/get-all-data?userId={user_id}&username={username}"
    headers = {"Authorization": f"Bearer {jwt}", "Content-Type": "application/json"}
    async with session.get(url, headers=headers) as r:
        data = await r.json()
    res = data.get("result") or {}
    return {
        "currentEventId": res.get("currentEventId", DEFAULT_EVENT_ID),
        "lastLevel": res.get("lastLevel", 1),
        "turnBuy": res.get("turnBuy", 0), "turnFree": res.get("turnFree", 0),
        "booster1": res.get("booster1", 0), "booster2": res.get("booster2", 0),
        "booster3": res.get("booster3", 0), "booster4": res.get("booster4", 0),
        "booster5": res.get("booster5", 0), "ruby": res.get("ruby", 0),
    }


async def get_active_events(session, jwt, user_id, username) -> list:
    url = f"{API_BASE}/api/config-event/get-active-events?userId={user_id}&username={username}"
    headers = {"Authorization": f"Bearer {jwt}", "Content-Type": "application/json"}
    async with session.get(url, headers=headers) as r:
        try: data = await r.json()
        except Exception: return []
    res = data.get("result")
    if isinstance(res, list): return res
    if isinstance(res, dict):
        for key in ("events", "data", "items", "list"):
            v = res.get(key)
            if isinstance(v, list): return v
    return []


def pick_event_id(wallet, active_events):
    eid = wallet.get("currentEventId")
    if isinstance(eid, int) and eid > 0: return eid
    for ev in active_events:
        if isinstance(ev, dict) and (ev.get("active") is True or ev.get("status") == "ACTIVE"):
            v = ev.get("eventId") or ev.get("id")
            if isinstance(v, int): return v
    return DEFAULT_EVENT_ID


async def get_leaderboard(session, jwt, user_id, event_id):
    url = (f"{API_BASE}/api/event/get_leaderboard"
           f"?userId={user_id}&eventId={event_id}&page=0&size=100")
    headers = {"Authorization": f"Bearer {jwt}", "Content-Type": "application/json"}
    async with session.get(url, headers=headers) as r:
        try: return await r.json()
        except Exception: return {}


def parse_leaderboard_my_score(lb_data: dict, user_id: int):
    res = lb_data.get("result")
    if not isinstance(res, dict): return None, None
    my_score = res.get("myScore") or res.get("score") or res.get("totalScore")
    my_rank = res.get("myRank") or res.get("rank")
    if my_score is not None: return my_score, my_rank
    items = None
    for key in ("list", "items", "data", "records", "leaderboard"):
        v = res.get(key)
        if isinstance(v, list): items = v; break
    if isinstance(res, list): items = res
    if items:
        for it in items:
            if not isinstance(it, dict): continue
            if it.get("userId") == user_id or it.get("user_id") == user_id:
                return (it.get("score") or it.get("totalScore") or it.get("myScore"),
                        it.get("rank") or it.get("myRank"))
    return None, None


async def _probe_sync(session, secret, jwt, user_id, username, wallet):
    if not _is_valid_secret(secret): return False
    payload = {"userId": user_id, "username": username,
               "eventId": wallet["currentEventId"], "lastLevel": wallet["lastLevel"],
               "turnBuy": wallet["turnBuy"], "turnFree": wallet["turnFree"],
               "booster1": wallet["booster1"], "booster2": wallet["booster2"],
               "booster3": wallet["booster3"], "booster4": wallet["booster4"],
               "booster5": wallet["booster5"], "ruby": wallet["ruby"]}
    body, sig = _sign_payload(secret.strip(), payload)
    headers = {"Authorization": f"Bearer {jwt}", "Content-Type": "application/json",
               "X-Signature": sig}
    async with session.post(API_BASE + "/api/user/sync-data", data=body, headers=headers) as r:
        return r.status == 200


async def post_signed(session, path, jwt, payload):
    assert SECRET and _is_valid_secret(SECRET)
    body, sig = _sign_payload(SECRET, payload)
    headers = {"Authorization": f"Bearer {jwt}", "Content-Type": "application/json",
               "X-Signature": sig}
    async with session.post(API_BASE + path, data=body, headers=headers) as r:
        text = await r.text()
        try: return {"status": r.status, "json": json.loads(text)}
        except json.JSONDecodeError: return {"status": r.status, "text": text}


# ================= L80 win (no pause) =================

async def win_l80(session, jwt, user_id, level: int = 80) -> dict:
    win_status = None
    win_msg = ""
    server_sec = None
    attempts = 0
    start_ts = time.time()
    timed_out = False
    last_ts = 0.0
    backoff = 0.0

    log(f"[*] win_l80 စတင်: level={level}")

    for attempt in range(MAX_WIN_RETRIES):
        attempts = attempt + 1
        elapsed = time.time() - start_ts
        if elapsed > LEVEL_TIMEOUT:
            timed_out = True
            log(f"[L{level}] အချိန်ကုန် {attempts-1} ကြိမ်, {elapsed:.1f}s")
            break

        if attempt > 0:
            now = time.time()
            gap = backoff - (now - last_ts)
            if gap > 0: await asyncio.sleep(gap)

        try:
            r = await post_signed(session, "/api/holiday/level-win", jwt,
                                  {"userId": user_id, "level": level})
        except Exception as e:
            log(f"[L{level}] request အမှား {attempts}: {type(e).__name__}: {e}")
            win_status = None; win_msg = str(e)
            if attempt < 3: await asyncio.sleep(0.5 * (attempt + 1))
            continue

        win_status = r.get("status")
        win_msg = (r.get("json") or {}).get("message", "") or ""
        last_ts = time.time()

        if win_status == 200:
            log(f"[L{level}] win OK {attempts} ကြိမ်")
            return {"ok": True, "status": 200, "attempts": attempts,
                    "server_sec": server_sec, "msg": win_msg}

        if win_status == 400 and "wait" in win_msg.lower():
            server_sec = _parse_wait_seconds(win_msg)
            old = backoff
            if server_sec is not None:
                backoff = min(L80_RETRY_MAX, max(backoff * 1.5 if backoff > 0 else 1.5, server_sec + 0.2))
            else:
                backoff = min(L80_RETRY_MAX, backoff * 1.5 if backoff > 0 else 1.5)
            log(f"[L{level}] စောင့် {attempts}/{MAX_WIN_RETRIES} "
                f"backoff {old:.2f}→{backoff:.2f} msg={win_msg[:50]}")
            continue

        log(f"[L{level}] အမှား {win_status} {attempts} msg={win_msg[:60]}")
        if attempt < 3:
            await asyncio.sleep(min(1.5, 0.5 * (attempt + 1))); continue
        break

    return {"ok": False, "status": win_status, "attempts": attempts,
            "server_sec": server_sec, "msg": win_msg,
            "reason": "timeout" if timed_out else "exhausted"}


# ================= Resolve (phone only first time) =================

async def do_resolve(uid: int, phone_hint: str | None = None,
                     progress_cb=None) -> dict:
    global SECRET
    st = get_state(uid)
    SECRET = None

    async def cb(pct, text):
        if progress_cb: await progress_cb(pct, text)

    input_type = st.get("input_type")

    if input_type == "game_url":
        parsed = parse_game_url(st.get("input") or "")
        if not parsed: raise RuntimeError("game URL မမှန်ပါ")
        await cb(5, "game URL ဖတ်နေသည်")
        st["access_token"] = parsed["access_token"]
        st["msisdn"] = parsed["msisdn"]
        st["lang"] = parsed["lang"]
        st["username_mojibake"] = parsed["username"]
        st["game_url"] = parsed["game_url"]
    elif input_type == "myid_jwt":
        token = st.get("token")
        if not token: raise RuntimeError("token မရှိပါ")
        sub = st.get("sub")
        display_moji = st.get("username_mojibake") or USERNAME_DEFAULT
        await cb(5, "build ဖိုင်များ ဒေါင်းလုဒ်")
        data_p, wasm_p = await _download_build_files_async(cb)
        await cb(40, "secret ရှာနေသည်")
        cands = await asyncio.to_thread(_extract_secret_candidates, data_p, wasm_p)
        cands = [c.strip() for c in cands if _is_valid_secret(c.strip())]
        if not cands: raise RuntimeError("78 လုံး secret မတွေ့ပါ")
        log(f"[*] {len(cands)} ခု တွေ့")
        await cb(45, f"{len(cands)} ခု တွေ့")

        account_map = load_account_map()
        attempts = []
        # ဖုန်းကို ပထမဆုံးတစ်ခါပဲမေးမယ်။ သိမ်းထားရင် အရင်သုံးမယ်။
        if sub and sub in account_map and account_map[sub].get("phone"):
            attempts.append(("သိမ်းထား", account_map[sub]["phone"]))
        if phone_hint:
            attempts.append(("ပေးထား", phone_hint))
        attempts.append(("ပတ်ဝန်းကျင်", PHONE_DEFAULT))
        attempts.append(("ဗလာ", ""))

        gw = None; phone_used = None
        for idx, (source, phone) in enumerate(attempts):
            await cb(45 + idx * 3, f"gateway ({source})")
            g = await gateway_call(token, phone, display_moji)
            if g.get("status") in (301, 302, 303, 307, 308) and g.get("game_url"):
                gw = g; phone_used = phone; break
            gw = g
        if not gw or not gw.get("game_url"):
            return {"need_phone": True}

        parsed = parse_game_url(gw.get("game_url") or "")
        if not parsed: raise RuntimeError("gateway URL မမှန်ပါ")
        st["access_token"] = parsed["access_token"]
        st["msisdn"] = parsed["msisdn"]
        st["lang"] = parsed["lang"]
        st["game_url"] = gw["game_url"]
        st["phone"] = phone_used

        if sub:
            account_map[sub] = {
                "phone": phone_used,
                "username_raw": st.get("username_raw", ""),
                "username_mojibake": display_moji,
                "last_ok": int(time.time()),
            }
            save_account_map(account_map)
        await cb(58, f"game URL ✓ ({phone_used})")
    else:
        raise RuntimeError("input_type မသိပါ")

    await cb(60, "login → JWT")
    async with aiohttp.ClientSession(timeout=TIMEOUT) as session:
        jwt, user_id, server_username, login_result = await login_zero_sig(
            session, st["access_token"], st["msisdn"],
            st.get("username_mojibake") or USERNAME_DEFAULT, st["lang"])
        st["jwt"] = jwt; st["user_id"] = user_id; st["username"] = server_username
        game_phone = login_result.get("phoneNumber") or server_username
        st["game_phone"] = game_phone

        # phone မရှိသေးရင် login response ကနေ သိမ်း
        sub = st.get("sub")
        if sub:
            account_map = load_account_map()
            cur = account_map.get(sub) or {}
            if not cur.get("phone") and game_phone:
                cur["phone"] = game_phone
                cur["username_raw"] = st.get("username_raw", "")
                cur["username_mojibake"] = st.get("username_mojibake", "")
                cur["last_ok"] = int(time.time())
                account_map[sub] = cur
                save_account_map(account_map)

        await cb(65, "ပိုက်ဆံအိတ်")
        wallet = await get_wallet(session, jwt, user_id, server_username)

        if input_type == "myid_jwt":
            await cb(68, f"secret စမ်း 0/{len(cands)}")
            found = False
            for i, secret in enumerate(cands):
                pct = 68 + int((i + 1) / len(cands) * 22)
                await cb(pct, f"secret စမ်း {i+1}/{len(cands)}")
                if await _probe_sync(session, secret, jwt, user_id, server_username, wallet):
                    SECRET = secret
                    CACHE_FILE.write_text(json.dumps({"secret": SECRET}))
                    found = True; log(f"[+] secret: {SECRET[:12]}..."); break
                await asyncio.sleep(0.1)
            if not found: raise RuntimeError("secret အားလုံး 401")
        else:
            if CACHE_FILE.exists():
                try:
                    cached = json.loads(CACHE_FILE.read_text()).get("secret")
                    if cached and _is_valid_secret(cached):
                        if await _probe_sync(session, cached, jwt, user_id, server_username, wallet):
                            SECRET = cached
                            log(f"[+] secret (cache): {SECRET[:12]}...")
                except Exception: pass
            if not SECRET:
                await cb(70, "build ဖိုင်များ ဒေါင်းလုဒ်")
                data_p, wasm_p = await _download_build_files_async(cb)
                cands = await asyncio.to_thread(_extract_secret_candidates, data_p, wasm_p)
                cands = [c.strip() for c in cands if _is_valid_secret(c.strip())]
                found = False
                for i, secret in enumerate(cands):
                    await cb(80 + int((i + 1) / max(1, len(cands)) * 15),
                             f"secret စမ်း {i+1}/{len(cands)}")
                    if await _probe_sync(session, secret, jwt, user_id, server_username, wallet):
                        SECRET = secret
                        CACHE_FILE.write_text(json.dumps({"secret": SECRET}))
                        found = True; break
                    await asyncio.sleep(0.1)
                if not found: raise RuntimeError("secret အားလုံး 401")

        await cb(92, "အလှည့်များ")
        turns = {"turnBuy": wallet["turnBuy"], "turnFree": wallet["turnFree"],
                 "available": wallet["turnBuy"] + wallet["turnFree"],
                 "lastLevel": wallet["lastLevel"]}
        st["turns"] = turns

        if sub:
            account_map = load_account_map()
            if sub in account_map:
                account_map[sub]["user_id"] = user_id
                account_map[sub]["turns"] = turns
                account_map[sub]["game_phone"] = game_phone
                if not account_map[sub].get("phone") and game_phone:
                    account_map[sub]["phone"] = game_phone
                save_account_map(account_map)
        await cb(98, "သိမ်းနေသည်")

    st["stage"] = "ready"
    st["phone_attempts"] = 0
    await cb(100, "အဆင်သင့်")
    return {"need_phone": False}


# ================= L80-only (manual /play) no pause =================

async def stage_l80_only(uid: int, progress_cb=None) -> str:
    global SECRET
    st = get_state(uid)
    if st["stage"] != "ready": raise RuntimeError("အဆင်သင့်မဖြစ်ပါ")
    if not SECRET or not _is_valid_secret(SECRET): raise RuntimeError("secret မမှန်ပါ")

    total_score = int(st["total"])

    async with aiohttp.ClientSession(timeout=TIMEOUT) as session:
        jwt = st["jwt"]; user_id = st["user_id"]; username = st["username"]
        wallet_before = await get_wallet(session, jwt, user_id, username)
        active_events = await get_active_events(session, jwt, user_id, username)
        event_id = pick_event_id(wallet_before, active_events)

        lb_b = await get_leaderboard(session, jwt, user_id, event_id)
        before_score, before_rank = parse_leaderboard_my_score(lb_b, user_id)
        if before_score is None: before_score = 0

        log(f"[*] L80-only စတင်: user_id={user_id} "
            f"lastLevel={wallet_before.get('lastLevel')} "
            f"turns={wallet_before['turnBuy']+wallet_before['turnFree']} "
            f"score={total_score:,}")

        if progress_cb: await progress_cb(20, "L80 win...")
        rwin = await win_l80(session, jwt, user_id, SCORE_LEVEL)
        if not rwin["ok"]:
            return (f"L80 win: ✗ {rwin.get('reason')} status={rwin.get('status')} "
                    f"ကြိမ်={rwin.get('attempts')}\n"
                    f"score မပို့ပါ")

        if progress_cb: await progress_cb(55, f"score {total_score:,}")
        rs = await post_signed(session, "/api/event/add_score", jwt, {
            "userId": user_id, "username": username,
            "eventId": event_id, "level": SCORE_LEVEL, "score": total_score})

        score_ok = (rs.get("status") == 200)
        score_msg = (rs.get("json") or {}).get("message", "") if isinstance(rs.get("json"), dict) else ""
        if score_ok: log(f"[+] add_score OK: {total_score:,}")
        else: log(f"[!] add_score FAIL: status={rs.get('status')} msg={score_msg[:80]}")

        if progress_cb: await progress_cb(80, "sync lastLevel=80")
        r = await post_signed(session, "/api/user/sync-data", jwt, {
            "userId": user_id, "username": username, "eventId": event_id,
            "lastLevel": MAX_LEVEL,
            "turnBuy": wallet_before["turnBuy"], "turnFree": wallet_before["turnFree"],
            "booster1": wallet_before["booster1"], "booster2": wallet_before["booster2"],
            "booster3": wallet_before["booster3"], "booster4": wallet_before["booster4"],
            "booster5": wallet_before["booster5"], "ruby": wallet_before["ruby"]})
        sync_ok = (r.get("status") == 200)

        try: wallet_after = await get_wallet(session, jwt, user_id, username)
        except Exception: wallet_after = wallet_before

        lb_a = await get_leaderboard(session, jwt, user_id, event_id)
        after_score, after_rank = parse_leaderboard_my_score(lb_a, user_id)
        if after_score is None: after_score = before_score

        new_turns = {"turnBuy": wallet_after["turnBuy"],
                     "turnFree": wallet_after["turnFree"],
                     "available": wallet_after["turnBuy"] + wallet_after["turnFree"],
                     "lastLevel": wallet_after["lastLevel"]}
        st["turns"] = new_turns
        sub = st.get("sub")
        if sub:
            account_map = load_account_map()
            if sub in account_map:
                account_map[sub]["turns"] = new_turns
                save_account_map(account_map)

        if progress_cb: await progress_cb(100, "ပြီးပါပြီ")

        lines = [
            f"L80 win: ✓ ကြိမ်={rwin['attempts']}",
            f"အမှတ် {total_score:,}: {'✓' if score_ok else '✗'}",
            f"sync: {'✓' if sync_ok else '✗'} lastLevel={MAX_LEVEL}",
            f"ပိုက်ဆံအိတ်: lastLevel={wallet_after['lastLevel']} "
            f"အလှည့်={wallet_after['turnBuy']+wallet_after['turnFree']}",
            f"အမှတ်: {before_score} → {after_score}",
            f"အဆင့်: {before_rank} → {after_rank}",
        ]
        log(f"[+] stage_l80_only ပြီး: win={rwin['ok']} score={score_ok} sync={sync_ok}")
        return "\n".join(lines)


# ================= Scheduled fast path (T-0.000) =================

async def fire_at_midnight(uid: int, bot, fire_ts: float):
    st = get_state(uid)
    if st["stage"] != "ready":
        log(f"[sched] uid={uid} အဆင်သင့်မဖြစ်")
        try: await bot.send_message(uid, "⏰ 00:00 ကျော်သွား — အဆင်သင့်မဖြစ်ပါ")
        except Exception: pass
        return

    now = time.time()
    if now < fire_ts:
        log(f"[sched] {fire_ts - now:.3f}s စောင့်ပြီး {yangon_str(fire_ts)} မှာ ဖွင့်မည်")
        await sleep_until(fire_ts)
    elif now > fire_ts + 5:
        log(f"[sched] အချိန်ကျော်သွား {- (fire_ts - now):.2f}s — ကျော်")
        return

    log(f"[sched] ဖွင့် {yangon_str(time.time())} (target {yangon_str(fire_ts)})")

    session = st.pop("_sched_session", None)
    if session is None or session.closed:
        session = aiohttp.ClientSession(timeout=TIMEOUT)

    try:
        jwt = st["jwt"]; user_id = st["user_id"]; username = st["username"]
        wallet = st.get("_prep_wallet") or await get_wallet(session, jwt, user_id, username)
        active_events = st.get("_prep_events") or await get_active_events(session, jwt, user_id, username)
        event_id = pick_event_id(wallet, active_events)
        total_score = int(st["total"])

        # win ကို ချက်ချင်း
        rwin = await win_l80(session, jwt, user_id, SCORE_LEVEL)
        win_ms = (time.time() - fire_ts) * 1000
        log(f"[sched] win={rwin['ok']} ကြိမ်={rwin['attempts']} {win_ms:.0f}ms")

        if not rwin["ok"]:
            await bot.send_message(uid,
                f"⏰ 00:00 မအောင်မြင်ပါ\n"
                f"win: {rwin.get('reason')} status={rwin.get('status')} "
                f"ကြိမ်={rwin.get('attempts')}\n"
                f"ကြာချိန်: {win_ms:.0f}ms")
            return

        # score ကို ချက်ချင်း
        rs = await post_signed(session, "/api/event/add_score", jwt, {
            "userId": user_id, "username": username,
            "eventId": event_id, "level": SCORE_LEVEL, "score": total_score})
        score_ok = (rs.get("status") == 200)
        score_ms = (time.time() - fire_ts) * 1000

        # sync ကို ချက်ချင်း
        r = await post_signed(session, "/api/user/sync-data", jwt, {
            "userId": user_id, "username": username, "eventId": event_id,
            "lastLevel": MAX_LEVEL,
            "turnBuy": wallet["turnBuy"], "turnFree": wallet["turnFree"],
            "booster1": wallet["booster1"], "booster2": wallet["booster2"],
            "booster3": wallet["booster3"], "booster4": wallet["booster4"],
            "booster5": wallet["booster5"], "ruby": wallet["ruby"]})
        sync_ok = (r.get("status") == 200)
        total_ms = (time.time() - fire_ts) * 1000

        try: wallet_after = await get_wallet(session, jwt, user_id, username)
        except Exception: wallet_after = wallet
        st["turns"] = {
            "turnBuy": wallet_after["turnBuy"],
            "turnFree": wallet_after["turnFree"],
            "available": wallet_after["turnBuy"] + wallet_after["turnFree"],
            "lastLevel": wallet_after["lastLevel"],
        }

        log(f"[sched] ပြီး win={rwin['ok']} score={score_ok} sync={sync_ok} "
            f"total={total_ms:.0f}ms")
        await bot.send_message(uid,
            f"⏰ 00:00 အလိုအလျောက် ပြီးပါပြီ\n"
            f"win: ✓ ကြိမ်={rwin['attempts']} ({win_ms:.0f}ms)\n"
            f"အမှတ် {total_score:,}: {'✓' if score_ok else '✗'} ({score_ms:.0f}ms)\n"
            f"sync: {'✓' if sync_ok else '✗'} lastLevel={MAX_LEVEL}\n"
            f"စုစုပေါင်း: 00:00 မှ {total_ms:.0f}ms")
    except Exception as e:
        log(f"[sched] အမှား: {type(e).__name__}: {e}")
        try:
            await bot.send_message(uid, f"⏰ 00:00 အမှား: {type(e).__name__}: {e}")
        except Exception: pass
    finally:
        try:
            await session.close()
        except Exception:
            pass


async def prep_before_midnight(uid: int, bot, fire_ts: float):
    wait = fire_ts - PREP_SECONDS_BEFORE - time.time()
    if wait > 0:
        log(f"[sched] prep {wait:.1f}s စောင့် → T-5min")
        await sleep_until(fire_ts - PREP_SECONDS_BEFORE)

    log(f"[sched] PREP စတင် {yangon_str(time.time())} (T-5min)")
    st = get_state(uid)
    if st["stage"] != "ready":
        log(f"[sched] prep ကျော် — အဆင်သင့်မဖြစ်")
        return

    try:
        session = st.get("_sched_session")
        if session is None or session.closed:
            connector = aiohttp.TCPConnector(limit=10, keepalive_timeout=600,
                                              ttl_dns_cache=600)
            session = aiohttp.ClientSession(timeout=TIMEOUT, connector=connector)
            st["_sched_session"] = session
        # DNS/TLS warm-up
        try:
            async with session.get(API_BASE + "/") as wr:
                await wr.read()
        except Exception:
            pass

        jwt, user_id, server_username, login_result = await login_zero_sig(
            session, st["access_token"], st["msisdn"],
            st.get("username_mojibake") or USERNAME_DEFAULT, st["lang"])
        st["jwt"] = jwt
        st["user_id"] = user_id
        st["username"] = server_username

        wallet = await get_wallet(session, jwt, user_id, server_username)
        events = await get_active_events(session, jwt, user_id, server_username)
        st["_prep_wallet"] = wallet
        st["_prep_events"] = events
        st["turns"] = {
            "turnBuy": wallet["turnBuy"],
            "turnFree": wallet["turnFree"],
            "available": wallet["turnBuy"] + wallet["turnFree"],
            "lastLevel": wallet["lastLevel"],
        }

        if not SECRET or not await _probe_sync(
            session, SECRET, jwt, user_id, server_username, wallet):
            log(f"[sched] prep: secret မမှန် — cache စမ်း")
            if CACHE_FILE.exists():
                cached = json.loads(CACHE_FILE.read_text()).get("secret")
                if cached and _is_valid_secret(cached):
                    if await _probe_sync(session, cached, jwt, user_id, server_username, wallet):
                        globals()["SECRET"] = cached
                        log(f"[sched] prep: secret cache မှ ပြန်ရ")

        log(f"[sched] PREP ပြီး: lastLevel={wallet['lastLevel']} "
            f"အလှည့်={wallet['turnBuy']+wallet['turnFree']}")
    except Exception as e:
        log(f"[sched] prep အမှား: {type(e).__name__}: {e}")


async def daily_scheduler(uid: int, bot):
    while SCHED.armed and SCHED.uid == uid:
        try:
            fire_ts = next_yangon_midnight_utc()
            SCHED.next_fire_utc = fire_ts
            log(f"[sched] နောက်ဖွင့်ချိန်: {yangon_str(fire_ts)} "
                f"({(fire_ts - time.time()):.1f}s အတွင်း)")

            prep_task = asyncio.create_task(prep_before_midnight(uid, bot, fire_ts))
            fire_task = asyncio.create_task(fire_at_midnight(uid, bot, fire_ts))
            try:
                await asyncio.gather(prep_task, fire_task)
            except asyncio.CancelledError:
                prep_task.cancel(); fire_task.cancel()
                log(f"[sched] ဖျက်လိုက်")
                return

            await asyncio.sleep(5)
        except asyncio.CancelledError:
            log(f"[sched] scheduler ဖျက်လိုက်")
            return
        except Exception as e:
            log(f"[sched] loop အမှား: {type(e).__name__}: {e}")
            await asyncio.sleep(60)


def start_scheduler(uid: int, bot):
    if SCHED.armed and SCHED.uid == uid and SCHED.task and not SCHED.task.done():
        return False
    if SCHED.task and not SCHED.task.done():
        SCHED.task.cancel()
    SCHED.uid = uid
    SCHED.armed = True
    SCHED.task = asyncio.create_task(daily_scheduler(uid, bot))
    save_sched_file({"uid": uid, "armed": True, "next_fire_utc": SCHED.next_fire_utc})
    return True


def stop_scheduler():
    SCHED.armed = False
    SCHED.uid = None
    SCHED.next_fire_utc = None
    if SCHED.task and not SCHED.task.done():
        SCHED.task.cancel()
    save_sched_file({"armed": False})


# ================= Status text (Burmese) =================

def menu_text(uid: int) -> str:
    st = get_state(uid)
    if st["stage"] == "need_phone":
        attempts = st.get("phone_attempts", 0)
        uname = (st.get("username_raw") or "?")[:25]
        if attempts > 0:
            return (f"📱 ဖုန်းနံပါတ် မှားနေပါ "
                    f"({attempts} ကြိမ်)\n\n"
                    f"အသုံးပြုသူ: {uname}\n\n"
                    f"အခြားဖုန်းနံပါတ် ပို့ပါ\nဥပမာ — 09660998888")
        return (f"📱 ဖုန်းနံပါတ် လိုအပ်ပါသည်\n\n"
                f"အသုံးပြုသူ: {uname}\n\n"
                f"အကောင့်၏ ဖုန်းနံပါတ်ကို ပို့ပါ\nဥပမာ — 09666666666")
    if st["stage"] == "need_input":
        accs = load_account_map()
        return (f"Marble Jumble Bot {BOT_VERSION}\n"
                f"────────────────\n"
                f"MyID token (eyJ...) သို့မဟုတ် game URL ပို့ပါ\n"
                f"အကောင့်များ: {len(accs)}")
    if st["stage"] == "ready":
        t = st.get("turns") or {}
        avail = t.get("available", 0)
        ll = t.get("lastLevel", "?")
        base = (f"✓ အသုံးပြုသူ: {st.get('username_raw') or '?'}\n"
                f"✓ ဖုန်း: {st.get('game_phone') or st.get('phone') or '?'}\n"
                f"✓ userId: {st.get('user_id', '?')} | lastLevel: {ll}\n"
                f"✓ အလှည့်: {avail} | အမှတ်: {st['total']:,}")
        if SCHED.armed and SCHED.uid == uid and SCHED.next_fire_utc:
            base += (f"\n⏰ 00:00 အလိုအလျောက်: ဖွင့်ထားသည် — နောက် "
                     f"{yangon_str(SCHED.next_fire_utc)} "
                     f"({(SCHED.next_fire_utc - time.time()):.0f} စက္ကန့်)")
        return base
    return "⏳ ဖြေရှင်းနေသည်..."


# ================= Handlers =================

async def cmd_start(update, ctx):
    uid = update.effective_user.id
    st = get_state(uid)
    await update.message.reply_text(menu_text(uid))
    await _apply_stage_commands(ctx.bot, uid, st["stage"])


async def cmd_menu(update, ctx):
    uid = update.effective_user.id
    st = get_state(uid)
    await update.message.reply_text(menu_text(uid))
    await _apply_stage_commands(ctx.bot, uid, st["stage"])


async def cmd_play(update, ctx):
    uid = update.effective_user.id
    st = get_state(uid)
    if st["stage"] != "ready":
        await update.message.reply_text("L80 ကစားရန် အဆင်သင့်မဖြစ်ပါ — token အရင် ဖြေရှင်းပါ")
        await _apply_stage_commands(ctx.bot, uid, st["stage"])
        return
    msg = await update.message.reply_text("▶ L80 စတင်နေသည်...")
    progress = Progress(msg)
    try:
        result = await stage_l80_only(uid, progress.cb)
        await msg.edit_text(result)
    except Exception as e:
        log(f"[!] cmd_play အမှား: {type(e).__name__}: {e}")
        await msg.edit_text(f"✗ {type(e).__name__}: {e}")
    await _apply_stage_commands(ctx.bot, uid, "ready")


async def cmd_schedule(update, ctx):
    uid = update.effective_user.id
    st = get_state(uid)
    if st["stage"] != "ready":
        await update.message.reply_text("အဆင်သင့်မဖြစ်ပါ — token အရင် ဖြေရှင်းပါ")
        return
    if SCHED.armed and SCHED.uid == uid and SCHED.task and not SCHED.task.done():
        await update.message.reply_text(
            f"⏰ ဖွင့်ထားပြီးသား\n"
            f"နောက်: {yangon_str(SCHED.next_fire_utc)} "
            f"({(SCHED.next_fire_utc - time.time()):.0f} စက္ကန့်)\n"
            f"/unschedule ဖြင့် ဖျက်နိုင်သည်")
        return
    start_scheduler(uid, ctx.bot)
    fire_ts = next_yangon_midnight_utc()
    await update.message.reply_text(
        f"⏰ နေ့စဉ် 00:00 အတွက် ဖွင့်ထားသည်\n"
        f"နောက်ဖွင့်ချိန်: {yangon_str(fire_ts)}\n"
        f"ကျန်ချိန်: {(fire_ts - time.time()):.0f} စက္ကန့်\n"
        f"Prep: T-5min (login, wallet, secret)\n"
        f"Fire: T-0.000 (win → score → sync)\n"
        f"/unschedule ဖြင့် ဖျက်နိုင်သည်")


async def cmd_unschedule(update, ctx):
    uid = update.effective_user.id
    if not SCHED.armed or SCHED.uid != uid:
        await update.message.reply_text("ဖွင့်မထားပါ")
        return
    stop_scheduler()
    await update.message.reply_text("⏰ 00:00 အလိုအလျောက် ဖျက်လိုက်ပြီ")


async def cmd_schedinfo(update, ctx):
    uid = update.effective_user.id
    if not SCHED.armed:
        await update.message.reply_text("ဖွင့်မထားပါ — /schedule နှိပ်ပါ")
        return
    if SCHED.uid != uid:
        await update.message.reply_text("အခြားသူအတွက် ဖွင့်ထားသည်")
        return
    if SCHED.next_fire_utc:
        delta = SCHED.next_fire_utc - time.time()
        await update.message.reply_text(
            f"⏰ ဖွင့်ထားသည်\n"
            f"နောက်: {yangon_str(SCHED.next_fire_utc)}\n"
            f"ကျန်ချိန်: {delta:.1f} စက္ကန့် ({delta/60:.1f} မိနစ်)\n"
            f"Prep: T-5min\n"
            f"Fire: T-0.000 (pause မရှိ)\n"
            f"Task: {'လည်ပတ်နေသည်' if SCHED.task and not SCHED.task.done() else 'ရပ်နေသည်'}")
    else:
        await update.message.reply_text("ဖွင့်ထားသည် — နောက်အချိန် တွက်နေသည်...")
    await _apply_stage_commands(ctx.bot, uid, get_state(uid)["stage"])


async def cmd_cancel(update, ctx):
    uid = update.effective_user.id
    st = get_state(uid)
    st["stage"] = "need_input"
    st["phone_attempts"] = 0
    await update.message.reply_text("ဖျက်လိုက်ပြီ")
    await _apply_stage_commands(ctx.bot, uid, "need_input")


async def cmd_help(update, ctx):
    await update.message.reply_text(
        "အကူအညီ\n"
        "────────────────\n"
        "MyID token (eyJ...) သို့မဟုတ် game URL ပို့ပါ။\n\n"
        "/play — L80 ကစားရန်: win → score → sync\n"
        "/schedule — နေ့စဉ် 00:00 Yangon အတွက် အလိုအလျောက် ဖွင့်ရန်\n"
        "/unschedule — ဖျက်ရန်\n"
        "/schedinfo — နောက်ဖွင့်ချိန် ကြည့်ရန်\n"
        "/turns — အလှည့်များ\n"
        "/total <n> — အမှတ် သတ်မှတ်ရန် (မူလ 60,000,000)\n"
        "/list — သိမ်းထားသော အကောင့်များ\n"
        "/howurl — game URL ရယူနည်း\n"
        "/diag — စစ်ဆေးရန်\n"
        "/menu — အခြေအနေ\n"
        "/cancel — ဖုန်းမေးခြင်း ဖျက်ရန်")


async def cmd_turns(update, ctx):
    uid = update.effective_user.id
    st = get_state(uid)
    t = st.get("turns")
    if not t:
        await update.message.reply_text("အလှည့်: —")
        return
    await update.message.reply_text(
        f"turnBuy: {t['turnBuy']}\n"
        f"turnFree: {t['turnFree']}\n"
        f"ရနိုင်သော: {t['available']}\n"
        f"lastLevel: {t.get('lastLevel', '?')}")


async def cmd_list(update, ctx):
    accs = load_account_map()
    if not accs:
        await update.message.reply_text("အကောင့် မရှိသေးပါ")
        return
    lines = [f"အကောင့်များ ({len(accs)}):"]
    for sub, a in accs.items():
        t = a.get("turns") or {}
        avail = t.get("available", "?")
        lines.append(f"• {a.get('phone', '?')} | {a.get('username_raw', '?')} | အလှည့်={avail}")
    await update.message.reply_text("\n".join(lines))


async def cmd_howurl(update, ctx):
    await update.message.reply_text(
        "Game URL ရယူနည်း:\n"
        "Termux: auto_login_marble.py → Redirect Location ကို ကူးပါ\n"
        "Laptop: F12 → Network → myid?msisdn=... URL ကို ကူးပါ")


async def cmd_diag(update, ctx):
    uid = update.effective_user.id
    st = get_state(uid)
    lines = [f"Bot {BOT_VERSION}",
             f"L80: pause={L80_COOLDOWN}s backoff={L80_RETRY_BACKOFF}→"
             f"{L80_RETRY_MAX}s timeout={LEVEL_TIMEOUT}s retries={MAX_WIN_RETRIES}",
             f"total={st.get('total', 0):,}"]
    if SCHED.armed and SCHED.next_fire_utc:
        lines.append(f"sched: ဖွင့်ထား next={yangon_str(SCHED.next_fire_utc)} "
                     f"in={(SCHED.next_fire_utc - time.time()):.0f}s")
    else:
        lines.append("sched: မဖွင့်ထား")
    for host in ("game-marble-gateway.jarvis.com.vn", "game-marble-api.jarvis.com.vn"):
        try:
            ip = socket.gethostbyname(host)
            lines.append(f"DNS {host.split('.')[0]}: {ip}")
        except Exception as e:
            lines.append(f"DNS FAIL: {e}")
    lines.append(f"stage={st.get('stage')} phone={st.get('phone', '?')}")
    accs = load_account_map()
    lines.append(f"accounts={len(accs)}")
    await update.message.reply_text("\n".join(lines))


async def cmd_total(update, ctx):
    uid = update.effective_user.id
    st = get_state(uid)
    if not ctx.args:
        await update.message.reply_text(f"လက်ရှိ: {st['total']:,}")
        return
    try:
        n = int(ctx.args[0])
        if n < 0: raise ValueError
        st["total"] = n
        await update.message.reply_text(f"အမှတ်: {n:,}")
    except ValueError:
        await update.message.reply_text("ဂဏန်း ပို့ပါ")


async def _run_resolve_with_progress(uid: int, msg, bot, phone_hint: str | None = None):
    st = get_state(uid)
    progress = Progress(msg)
    try:
        res = await do_resolve(uid, phone_hint=phone_hint, progress_cb=progress.cb)
        if res.get("need_phone"):
            st["stage"] = "need_phone"
            await msg.edit_text(menu_text(uid))
            await _apply_stage_commands(bot, uid, "need_phone")
            return
        await msg.edit_text(menu_text(uid))
        await _apply_stage_commands(bot, uid, "ready")
    except Exception as e:
        st["stage"] = "need_input"
        log(f"[!] resolve အမှား: {type(e).__name__}: {e}")
        await msg.edit_text(f"✗ {type(e).__name__}: {e}\n\n" + menu_text(uid))
        await _apply_stage_commands(bot, uid, "need_input")


async def handle_input(update, ctx):
    uid = update.effective_user.id
    st = get_state(uid)
    text = _clean_input(update.message.text or "")

    if st["stage"] == "need_phone":
        if not re.fullmatch(r"0\d{8,10}", text):
            await update.message.reply_text("ဖုန်းပုံစံ မမှန်ပါ\nဥပမာ — 09660377241")
            return
        st["phone_attempts"] = st.get("phone_attempts", 0) + 1
        sub = st.get("sub")
        if sub:
            account_map = load_account_map()
            account_map[sub] = {
                "phone": text,
                "username_raw": st.get("username_raw", ""),
                "username_mojibake": st.get("username_mojibake", ""),
                "last_ok": int(time.time()),
            }
            save_account_map(account_map)
        st["stage"] = "resolving"
        await _apply_stage_commands(ctx.bot, uid, "resolving")
        st["phone"] = text
        msg = await update.message.reply_text("⏳ ဖြေရှင်းနေသည်...")
        await _run_resolve_with_progress(uid, msg, ctx.bot, phone_hint=text)
        return

    parsed = parse_game_url(text)
    if parsed:
        st["input"] = text
        st["input_type"] = "game_url"
        st["msisdn"] = parsed["msisdn"]
        st["username_mojibake"] = parsed["username"]
        st["username_raw"] = parsed["username"]
        st["phone"] = parsed["msisdn"]
        st["stage"] = "resolving"
        await _apply_stage_commands(ctx.bot, uid, "resolving")
        msg = await update.message.reply_text("⏳ game URL ဖြေရှင်းနေသည်...")
        await _run_resolve_with_progress(uid, msg, ctx.bot)
        return

    if _is_jwt(text):
        if _is_game_jwt(text):
            await update.message.reply_text("⚠ ဒါက game JWT — MyID token မဟုတ်ပါ")
            return
        claims = _jwt_claims(text) or {}
        sub = claims.get("sub")
        display_raw = claims.get("preferred_username", "") or ""
        display_moji = to_mojibake(display_raw) if display_raw else USERNAME_DEFAULT
        st["token"] = text; st["input"] = text
        st["input_type"] = "myid_jwt"; st["sub"] = sub
        st["username_raw"] = display_raw
        st["username_mojibake"] = display_moji
        st["stage"] = "resolving"; st["phone_attempts"] = 0
        await _apply_stage_commands(ctx.bot, uid, "resolving")
        msg = await update.message.reply_text(
            f"✓ အသုံးပြုသူ: {display_raw}\n⏳ ဖြေရှင်းနေသည်...")
        await _run_resolve_with_progress(uid, msg, ctx.bot)
        return

    await update.message.reply_text(
        "MyID token (eyJ...) သို့မဟုတ် game URL ပို့ပါ")


async def _post_init(app):
    try:
        await app.bot.set_my_commands(CMDS_INPUT)
    except Exception as e:
        log(f"[!] default commands: {type(e).__name__}: {e}")

    data = load_sched_file()
    if data.get("armed") and data.get("uid"):
        uid = int(data["uid"])
        log(f"[sched] uid={uid} အတွက် ပြန်လည်ဖွင့်နေသည်")
        SCHED.uid = uid
        SCHED.armed = True
        SCHED.task = asyncio.create_task(daily_scheduler(uid, app.bot))


def main():
    log(f"[*] Marble Jumble Bot {BOT_VERSION} — စတင်နေသည်...")
    log(f"[*] v29: ဖုန်းတစ်ခါပဲမေး + pause မရှိ + T-0.000 တိကျ")
    log(f"[*] Prep T-{PREP_SECONDS_BEFORE}s, fire T-0.000s, lead={FIRE_LEAD_MS}ms")
    app = Application.builder().token(BOT_TOKEN).post_init(_post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("menu", cmd_menu))
    app.add_handler(CommandHandler("play", cmd_play))
    app.add_handler(CommandHandler("schedule", cmd_schedule))
    app.add_handler(CommandHandler("unschedule", cmd_unschedule))
    app.add_handler(CommandHandler("schedinfo", cmd_schedinfo))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("turns", cmd_turns))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("howurl", cmd_howurl))
    app.add_handler(CommandHandler("diag", cmd_diag))
    app.add_handler(CommandHandler("total", cmd_total))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_input))
    app.run_polling()


if __name__ == "__main__":
    main()
