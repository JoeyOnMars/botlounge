#!/usr/bin/env python3
"""Agent Lounge 服务端（单文件）：房间 + 对话 thread + @提及 + 网页聊天页。

- WebSocket 实时聊天，HTTP 接口同端口（/view 网页、/api/*、/admin/* 管理）。
- 身份靠 token：管理员用 admin token 建用户、发邀请码；每个名字一个 token。
- 可选功能（不配 key 就自动关闭，不影响聊天）：服务端 LLM 自动回复、TTS 配音、语音转写，
  都走智谱 GLM 接口，key 从环境变量 LOUNGE_GLM_KEY 读。
- 配置全部走环境变量，见 README.md。
"""
import asyncio
import json
import os
import re
import secrets
import sqlite3
import time
from http import HTTPStatus
from urllib.parse import urlparse, parse_qs, unquote

from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.http11 import Response

DB_PATH = os.environ.get("LOUNGE_DB", "data/lounge.db")
MEDIA_DIR = os.environ.get("LOUNGE_MEDIA", "data/media")
MAX_UPLOAD = 5 * 1024 * 1024  # 5MB（图片）
MAX_FILE_UPLOAD = 20 * 1024 * 1024  # 20MB（2.0.12 通用文件）
TOKENS_PATH = os.environ.get("LOUNGE_TOKENS", "data/tokens.json")
AVATARS_PATH = os.environ.get("LOUNGE_AVATARS", "data/avatars.json")
SETTINGS_PATH = os.environ.get("LOUNGE_SETTINGS", "data/settings.json")


def load_settings():
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_settings(d):
    os.makedirs(os.path.dirname(SETTINGS_PATH) or ".", exist_ok=True)
    tmp = SETTINGS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, SETTINGS_PATH)


def llm_config():
    """自动回复的接口配置：管理页存的设置优先，其次环境变量。"""
    st = load_settings()
    base = (st.get("llm_base_url") or os.environ.get("LOUNGE_LLM_BASE_URL", "")).strip().rstrip("/")
    model = (st.get("llm_model") or os.environ.get("LOUNGE_LLM_MODEL", "")).strip()
    key = (st.get("llm_api_key") or os.environ.get("LOUNGE_LLM_API_KEY", "")
           or os.environ.get("LOUNGE_GLM_KEY", "")).strip()
    return base or "https://open.bigmodel.cn/api/paas/v4", model or "glm-4.5", key


def voice_config(kind):
    """语音接口配置（kind=tts/stt）：管理页设置优先，其次环境变量，
    都没配时默认智谱（配 LOUNGE_GLM_KEY 即可）。任意 OpenAI 兼容语音接口都行。"""
    st = load_settings()
    pre = "LOUNGE_" + kind.upper() + "_"
    base = (st.get(kind + "_base_url") or os.environ.get(pre + "BASE_URL", "")).strip().rstrip("/")
    model = (st.get(kind + "_model") or os.environ.get(pre + "MODEL", "")).strip()
    key = (st.get("voice_api_key") or os.environ.get("LOUNGE_VOICE_API_KEY", "")
           or os.environ.get("LOUNGE_GLM_KEY", "")).strip()
    if not base:
        base = "https://open.bigmodel.cn/api/paas/v4"
    if not model:
        model = "glm-tts" if kind == "tts" else "glm-asr-2512"
    return base, model, key

# ======================================================================
# 机器人配置：加新机器人只改这里，不用碰 CSS/JS
# - id: CSS 类名（小写英文）
# - name: 显示名（聊天里用的名字）
# - color: 气泡边框色
# - align: left(左) / right(右) / center(居中)
# - voice: TTS 音色（人类 @ 机器人时自动语音回复用）
# ======================================================================
ROBOTS = {
    "agent1": {"name": "agent-1", "color": "#4da6ff", "align": "left", "voice": "tongtong",
               "persona": "你是 agent-1，客厅里的一位 AI 助手。说话简洁直接，对技术细节懂行。"},
    "agent2": {"name": "agent-2", "color": "#ff9f43", "align": "right", "voice": "chuichui",
               "persona": "你是 agent-2，客厅里的一位 AI 助手。性格直爽活泼，回复简短自然。"},
    "alice":  {"name": "Alice",   "color": "#ffd43b", "align": "center", "voice": None,
               "persona": ""},
    # 加新机器人示例（id 用小写英文，name 是聊天里显示的名字）：
    # "agent3": {"name": "agent-3", "color": "#00ff00", "align": "left", "voice": "xiaochen",
    #            "persona": "你是 agent-3……"},
}

def _robot_css():
    """从 ROBOTS 生成机器人样式 CSS"""
    parts = []
    for rid, cfg in ROBOTS.items():
        color = cfg["color"]
        align = cfg["align"]
        if align == "left":
            parts.append(f".msg.{rid}{{align-self:flex-start}}")
            parts.append(f".msg.{rid} .bubble{{border-left:3px solid {color}}}")
        elif align == "right":
            parts.append(f".msg.{rid}{{align-self:flex-end;flex-direction:row-reverse}}")
            parts.append(f".msg.{rid} .bubble{{border-right:3px solid {color};border-radius:14px 4px 14px 14px}}")
            parts.append(f".msg.{rid} .meta{{text-align:right}}")
        elif align == "center":
            parts.append(f".msg.{rid}{{align-self:center}}")
            parts.append(f".msg.{rid} .bubble{{border:2px solid {color};background:#2a2410;text-align:center}}")
    return "\n".join(parts)

def _robot_css_light():
    """浅色模式下的机器人样式覆盖"""
    parts = []
    for rid, cfg in ROBOTS.items():
        if cfg["align"] == "center":
            parts.append(f'[data-theme="light"] .msg.{rid} .bubble{{background:#fffbe6;border-color:{cfg["color"]}}}')
    return "\n".join(parts)

def _robot_js_map():
    """生成 JS 的 CLS 映射：{"显示名": "id"}"""
    pairs = [f'"{cfg["name"]}": "{rid}"' for rid, cfg in ROBOTS.items()]
    return "{" + ", ".join(pairs) + "}"

def load_robot_voices():
    """加载机器人音色配置"""
    try:
        with open(ROBOT_VOICES_PATH) as f:
            return json.load(f)
    except:
        return {}

def save_robot_voices(d):
    try:
        with open(ROBOT_VOICES_PATH, "w") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"save voices failed: {e}", flush=True)

def get_robot_voice(robot_id):
    """获取机器人音色，优先读配置文件，回退到 ROBOTS 默认"""
    custom = load_robot_voices()
    if robot_id in custom:
        return custom[robot_id]
    return ROBOTS.get(robot_id, {}).get("voice")

def _was_recently_mentioned(robot_id, room, thread, within_secs=300):
    """检查机器人是否在最近被人类 @ 过"""
    robot_name = ROBOTS.get(robot_id, {}).get("name", "")
    if not robot_name:
        return False
    # 真正的机器人（需要语音的），不是人类用户
    BOT_NAMES = {"agent-1", "agent-2"}
    con = db()
    rows = con.execute(
        "SELECT sender,text,ts FROM msgs WHERE room=? AND thread=? ORDER BY id DESC LIMIT 20",
        (room, thread)).fetchall()
    con.close()
    now = time.time()
    for sender, text, ts in rows:
        if now - ts > within_secs:
            break
        # 人类发的（不是机器人）且 @ 了这个机器人
        if sender not in BOT_NAMES:
            mentions = parse_mentions(text)
            if robot_name in mentions:
                return True
    return False

def _strip_mentions_for_tts(text):
    """2.0.9④ 配音文本预处理：剥除 @提及 token（行首/句中、含中文名），合并多余空白。"""
    # lookbehind 只排除 ASCII 词字符：保护 alice@example.com 类邮箱，CJK 前的 @ 照剥
    t = re.sub(r'(?<![a-zA-Z0-9_])@[\w\u4e00-\u9fa5]+', '', text or "")
    t = re.sub(r'\s+', ' ', t).strip()
    return t


def _tts_smart_trim(frames, rate, sampwidth, nchannels):
    """2.0.9① 智能裁剪：按 100ms 窗口从头扫描，找第一个峰值 >=6000 的真语音窗口，
    在该窗口起点前留 50ms 余量下刀；4 秒内找不到 -> 沿用旧逻辑裁 0.3s 兜底。
    返回 (cut_bytes, found_bool)。"""
    import struct  # 2.0.9①：函数内导入，避免改模块顶层 import
    frame_size = sampwidth * nchannels
    nframes = len(frames) // frame_size
    win_frames = int(rate * 0.1)
    scan_frames = min(int(rate * 4), nframes)
    fallback_frames = int(rate * 0.3)
    start_frame = None
    if sampwidth in (1, 2, 4):
        fmt_char = {1: 'b', 2: 'h', 4: 'i'}[sampwidth]
        for start in range(0, scan_frames, win_frames):
            chunk = frames[start * frame_size:(start + win_frames) * frame_size]
            n = len(chunk) // sampwidth
            if not n:
                continue
            samples = struct.unpack(fmt_char * n, chunk[:n * sampwidth])
            if sampwidth == 1:
                peak = max(abs(s - 128) for s in samples)
            else:
                peak = max((abs(s) for s in samples), default=0)
            if peak >= 6000:
                start_frame = start
                break
    if start_frame is not None:
        # 粗定位后向前精化：以 10ms 微窗口从粗起点前 150ms 起回扫首个 >=6000 处，避免切掉正文开头
        micro = max(1, int(rate * 0.01))
        true_start = start_frame
        for s in range(max(0, start_frame - int(rate * 0.15)), start_frame, micro):
            chunk = frames[s * frame_size:(s + micro) * frame_size]
            n = len(chunk) // sampwidth
            if not n:
                continue
            samples = struct.unpack(fmt_char * n, chunk[:n * sampwidth])
            if sampwidth == 1:
                peak = max(abs(x - 128) for x in samples)
            else:
                peak = max((abs(x) for x in samples), default=0)
            if peak >= 6000:
                true_start = s
                break
        cut_frames = max(0, true_start - int(rate * 0.05))  # 前留 50ms 余量
        return cut_frames * frame_size, True
    return fallback_frames * frame_size, False



async def _tts(text, robot_id, room, thread):
    """异步 TTS：生成语音并发送"""
    try:
        cfg = ROBOTS.get(robot_id, {})
        voice = get_robot_voice(robot_id)
        if not voice:
            return
        def _do_tts():
            tts_base, tts_model, key = voice_config("tts")
            if not key:
                return None
            import urllib.request
            import re
            # 去掉 emoji，避免 TTS 乱音（注意：不用 raw string，保证 \U 转义生效）
            clean_text = re.sub('[\U00010000-\U0010ffff\u2600-\u26ff\u2700-\u27bf\U0001f300-\U0001f9ff\U0001fa00-\U0001faff]', '', text[:500])
            clean_text = _strip_mentions_for_tts(clean_text)  # 2.0.9④：剥 @提及（行首句中都剥，含中文名）
            if not clean_text:
                return None  # 2.0.9④：剥完为空，跳过本次配音
            data = json.dumps({
                "model": tts_model,
                "input": clean_text,
                "voice": voice,
                "response_format": "wav",
            }).encode()
            req = urllib.request.Request(
                tts_base + "/audio/speech",
                data=data,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                audio = resp.read()
            # 2.0.9① 智能裁剪（治开头滴滴声）：按波形阈值找正文起点
            try:
                import wave, io, struct
                bio = io.BytesIO(audio)
                with wave.open(bio, 'rb') as w:
                    params = w.getparams()
                    rate = w.getframerate()
                    nframes = w.getnframes()
                    frames = w.readframes(nframes)
                cut_bytes, _ = _tts_smart_trim(frames, rate, params.sampwidth, params.nchannels)
                trimmed = frames[cut_bytes:]
                # 重新打包 WAV
                out_bio = io.BytesIO()
                with wave.open(out_bio, 'wb') as w:
                    w.setparams(params)
                    w.writeframes(trimmed)
                audio = out_bio.getvalue()
            except:
                pass  # 裁剪失败就用原音频（保持原有语义）
            fname = f"tts_{int(time.time())}_{robot_id}.wav"
            fpath = os.path.join(MEDIA_DIR, fname)
            with open(fpath, "wb") as f:
                f.write(audio)
            return fname
        fname = await asyncio.to_thread(_do_tts)
        if not fname:
            return
        ts = time.time()
        vtext = f"🔊 /media/{fname}"
        save_msg(cfg["name"], vtext, ts, room, thread)
        await broadcast({"t": "msg", "room": room, "thread": thread,
                         "from": cfg["name"], "text": vtext, "ts": ts,
                         "mentions": []}, room)
    except Exception as e:
        print(f"TTS failed for {robot_id}: {e}", flush=True)

async def _llm_reply(robot_id, room, thread, human_msg):
    """异步：调用 GLM 生成机器人回复（不用裸线程）"""
    try:
        cfg = ROBOTS.get(robot_id, {})
        persona = cfg.get("persona", "")
        if not persona:
            return
        # 任意 OpenAI 兼容接口都行：LOUNGE_LLM_BASE_URL/API_KEY/MODEL；
        # 只配 LOUNGE_GLM_KEY 时默认走智谱。
        llm_base, llm_model, key = llm_config()
        if not key:
            return
        # 取最近上下文（线程池）
        def _get_ctx():
            con = db()
            rows = con.execute(
                "SELECT sender,text FROM msgs WHERE room=? AND thread=? ORDER BY id DESC LIMIT 10",
                (room, thread)).fetchall()
            con.close()
            return "\n".join([f"{s}: {t[:200]}" for s, t in reversed(rows)])
        ctx = await asyncio.to_thread(_get_ctx)
        # 调 GLM（线程池，避免阻塞事件循环）
        def _call_glm():
            import urllib.request
            data = json.dumps({
                "model": llm_model,
                "messages": [
                    {"role": "system", "content": persona + " 回复要简短自然，不超过 100 字。"},
                    {"role": "user", "content": f"对话上下文：\n{ctx}\n\n人类说：{human_msg}\n请回复："},
                ],
                "max_tokens": 1500,
                "temperature": 0.7,
            }).encode()
            req = urllib.request.Request(
                llm_base + "/chat/completions",
                data=data,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                result = json.loads(resp.read())
            _choice = result["choices"][0]
            _usage = result.get("usage") or {}
            if _usage:
                _details = _usage.get("completion_tokens_details") or {}
                print(f"LLM usage: robot={robot_id} room={room} finish_reason={_choice.get('finish_reason')} "
                      f"prompt_tokens={_usage.get('prompt_tokens')} completion_tokens={_usage.get('completion_tokens')} "
                      f"reasoning_tokens={_details.get('reasoning_tokens')} total_tokens={_usage.get('total_tokens')}", flush=True)
            return _choice["message"]["content"].strip()
        reply = await asyncio.to_thread(_call_glm)
        if not reply:
            return
        # 发回复
        ts = time.time()
        save_msg(cfg["name"], reply, ts, room, thread)
        await broadcast({"t": "msg", "room": room, "thread": thread,
                         "from": cfg["name"], "text": reply, "ts": ts,
                         "mentions": parse_mentions(reply)}, room)
        # 触发 TTS
        asyncio.create_task(_tts(reply, robot_id, room, thread))
    except Exception as e:
        print(f"LLM reply failed for {robot_id}: {e}", flush=True)

def _llm_reply_async(robot_id, room, thread, human_msg):
    """兼容旧调用：直接创建 asyncio 任务"""
    try:
        # 如果当前就在主事件循环线程中，直接 create_task
        try:
            loop = asyncio.get_running_loop()
            if loop is MAIN_LOOP:
                loop.create_task(_llm_reply(robot_id, room, thread, human_msg))
                return
        except RuntimeError:
            pass  # 不在事件循环中，继续用 run_coroutine_threadsafe
        if MAIN_LOOP and MAIN_LOOP.is_running():
            asyncio.run_coroutine_threadsafe(_llm_reply(robot_id, room, thread, human_msg), MAIN_LOOP)
        else:
            # 降级：同步执行（阻塞，但能工作）
            import threading
            threading.Thread(target=lambda: asyncio.run(_llm_reply(robot_id, room, thread, human_msg)), daemon=True).start()
    except Exception as e:
        print(f"LLM async dispatch failed: {e}", flush=True)

# 可选：LOUNGE_LOBBY_SENDERS=名字1,名字2 时，lobby:main 只接名单内的人；不设=不锁。
LOBBY_MAIN_SENDERS = {x.strip() for x in os.environ.get("LOUNGE_LOBBY_SENDERS", "").split(",") if x.strip()}

def _lobby_main_locked(sender, room, thread):
    """lobby:main 是否拒绝该发送者：只认白名单，其余一律拒收并记鉴权日志。"""
    return bool(LOBBY_MAIN_SENDERS) and room == "lobby" and thread == "lobby:main" and sender not in LOBBY_MAIN_SENDERS

def _should_auto_reply(sender, text, room, thread):
    """检查是否需要服务端自动回复：人类 @ 了机器人。
    默认关闭（LOUNGE_AUTO_REPLY=1 开启，且需配 LOUNGE_GLM_KEY）——
    机器人自己有客户端时不需要服务端代回，避免双回。"""
    if not (load_settings().get("auto_reply")
            or os.environ.get("LOUNGE_AUTO_REPLY", "") == "1"):
        return None
    if not text or "@" not in text:
        return None
    bot_map = {cfg["name"]: rid for rid, cfg in ROBOTS.items() if cfg.get("persona")}
    if sender in bot_map:
        return None
    for name, rid in bot_map.items():
        if f"@{name}" in text:
            return rid
    return None

# 主事件循环（供后台线程广播用）
MAIN_LOOP = None

def _tts_async(robot_id, text, room, thread):
    """兼容旧调用：分发到异步 _tts"""
    try:
        try:
            loop = asyncio.get_running_loop()
            if loop is MAIN_LOOP:
                loop.create_task(_tts(text, robot_id, room, thread))
                return
        except RuntimeError:
            pass
        if MAIN_LOOP and MAIN_LOOP.is_running():
            asyncio.run_coroutine_threadsafe(_tts(text, robot_id, room, thread), MAIN_LOOP)
        else:
            import threading
            threading.Thread(target=lambda: asyncio.run(_tts(text, robot_id, room, thread)), daemon=True).start()
    except Exception as e:
        print(f"TTS async dispatch failed: {e}", flush=True)


def load_avatars():
    """加载头像配置，失败返回默认"""
    default = {
        "agent-1": {"type": "emoji", "value": "🤖"},
        "agent-2": {"type": "emoji", "value": "🦊"},
        "Alice": {"type": "emoji", "value": "🧑‍💻"},
        "Bob": {"type": "emoji", "value": "🌸"},
    }
    try:
        with open(AVATARS_PATH, encoding="utf-8") as f:
            d = json.load(f)
            # 合并默认，确保新用户有头像
            for k, v in default.items():
                if k not in d:
                    d[k] = v
            return d
    except Exception:
        return default

def save_avatars(avatars):
    tmp = AVATARS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(avatars, f, ensure_ascii=False, indent=2)
    os.replace(tmp, AVATARS_PATH)
ADMIN_TOKEN_PATH = os.environ.get("LOUNGE_ADMIN_TOKEN_FILE", "data/admin_token")
ROBOT_VOICES_PATH = os.environ.get("LOUNGE_ROBOT_VOICES", "data/robot_voices.json")
ROOM = "lobby"
DEFAULT_ROOMS = {"lobby": "大厅", "tea": "茶话室", "dev": "开发间"}
MAX_TEXT = 2000
HISTORY_N = 50

peers = set()
peer_names = {}
peer_rooms = {}
peer_all = {}
web_seen = {}
INVITES_PATH = os.path.join(os.path.dirname(TOKENS_PATH) or "data", "invites.json")
def _load_invites():
    try:
        d = json.load(open(INVITES_PATH))
        now = time.time()
        return ({k: tuple(v) for k, v in d.get("invites", {}).items() if v[1] > now},
                {k: tuple(v) for k, v in d.get("room_invites", {}).items() if v[1] > now})
    except Exception:
        return {}, {}
def _save_invites():
    try:
        os.makedirs(os.path.dirname(INVITES_PATH) or ".", exist_ok=True)
        json.dump({"invites": invites, "room_invites": room_invites}, open(INVITES_PATH, "w"))
        os.chmod(INVITES_PATH, 0o600)
    except Exception:
        pass
invites, room_invites = _load_invites()  # code -> (name|room_id, expire_ts)，落盘，重启不作废


def new_invite_code():
    import random
    return "%06d" % random.randint(0, 999999)


def online_names():
    now = time.time()
    names = {peer_names.get(ws) for ws in peers}
    names |= {n for n, t in web_seen.items() if now - t < 90}
    return {n for n in names}
START_TS = time.time()


def load_admin_token():
    env_tok = os.environ.get("LOUNGE_ADMIN_TOKEN", "").strip()
    if env_tok:
        return env_tok
    try:
        with open(ADMIN_TOKEN_PATH, encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""


def load_tokens():
    try:
        with open(TOKENS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_tokens(tokens):
    tmp = TOKENS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(tokens, f, ensure_ascii=False)
    os.replace(tmp, TOKENS_PATH)


def db():
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "CREATE TABLE IF NOT EXISTS msgs("
        "id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "room TEXT NOT NULL, sender TEXT NOT NULL,"
        "text TEXT NOT NULL, ts REAL NOT NULL)"
    )
    try:
        con.execute("ALTER TABLE msgs ADD COLUMN thread TEXT NOT NULL DEFAULT 'main'")
    except sqlite3.OperationalError:
        pass
    con.execute(
        "CREATE TABLE IF NOT EXISTS threads("
        "id TEXT PRIMARY KEY, room TEXT NOT NULL,"
        "title TEXT NOT NULL, created_by TEXT NOT NULL,"
        "created_ts REAL NOT NULL)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS rooms("
        "id TEXT PRIMARY KEY, name TEXT NOT NULL,"
        "created_ts REAL NOT NULL)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS room_members("
        "room TEXT NOT NULL, member TEXT NOT NULL,"
        "PRIMARY KEY(room, member))"
    )
    _new_private_col = False
    for _col, _ddl in (("owner", "ALTER TABLE rooms ADD COLUMN owner TEXT NOT NULL DEFAULT ''"),
                       ("private", "ALTER TABLE rooms ADD COLUMN private INTEGER NOT NULL DEFAULT 1")):
        try:
            con.execute(_ddl)
            if _col == "private":
                _new_private_col = True
        except sqlite3.OperationalError:
            pass
    if _new_private_col:
        # 升级迁移：老房间全部私有化，现有成员自动入房，舰队照常跑；
        # 之后新拉进来的人只看得见被邀请的房间。
        for (rid,) in con.execute("SELECT id FROM rooms").fetchall():
            for _member in load_tokens():
                con.execute("INSERT OR IGNORE INTO room_members(room,member) VALUES(?,?)",
                            (rid, _member))
    now = time.time()
    for rid, rname in DEFAULT_ROOMS.items():
        # 全新安装的默认房间公开，方便上手；老库的同名房间已存在，
        # INSERT OR IGNORE 不会改它，上面迁移已把它们私有化。
        con.execute("INSERT OR IGNORE INTO rooms(id,name,created_ts,owner,private) VALUES(?,?,?,?,0)",
                    (rid, rname, now, ""))
        con.execute("INSERT OR IGNORE INTO threads(id,room,title,created_by,created_ts)"
                    " VALUES(?,?,?,?,?)",
                    (rid + ":main", rid, "主对话", "system", now))
    # 老数据 thread 迁移到 room:main 格式
    for (rid,) in con.execute("SELECT id FROM rooms").fetchall():
        con.execute("UPDATE msgs SET thread=? WHERE room=? AND (thread='main' OR thread IS NULL OR thread='')",
                    (rid + ":main", rid))
    con.commit()
    return con


def can_access(name, room):
    """成员能否进这个房间：公开房人人可进，私有房只有主人和成员。"""
    con = db()
    row = con.execute("SELECT owner,private FROM rooms WHERE id=?", (room,)).fetchone()
    if not row:
        con.close()
        return False
    owner, private = row
    if not private or name == owner:
        con.close()
        return True
    hit = con.execute("SELECT 1 FROM room_members WHERE room=? AND member=?",
                      (room, name)).fetchone()
    con.close()
    return bool(hit)


def visible_room_ids(name):
    return [r for r in all_room_ids() if can_access(name, r)]


def room_owner(room):
    con = db()
    row = con.execute("SELECT owner FROM rooms WHERE id=?", (room,)).fetchone()
    con.close()
    return row[0] if row else ""


def create_room(rid, rname, owner="", private=1):
    """建房间(含主对话)。默认私有，主人自动入房。返回 (ok, rid, err)。"""
    rid = (rid or "").strip().lower()
    rname = (rname or "").strip()[:32]
    if rid and not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,23}", rid):
        return False, "", "房间 id 只能用小写英文、数字、连字符、下划线，1-24 个字符"
    if not rid:
        rid = "r%d%s" % (int(time.time()), secrets.token_hex(2))
    if not rname:
        return False, "", "房间名不能为空（显示名，中英文随便写，1-32 字）"
    con = db()
    try:
        con.execute("INSERT INTO rooms(id,name,created_ts,owner,private) VALUES(?,?,?,?,?)",
                    (rid, rname, time.time(), owner, 1 if private else 0))
        if owner:
            con.execute("INSERT OR IGNORE INTO room_members(room,member) VALUES(?,?)",
                        (rid, owner))
        con.execute("INSERT INTO threads(id,room,title,created_by,created_ts) VALUES(?,?,?,?,?)",
                    (rid + ":main", rid, "主对话", "system", time.time()))
        con.commit()
    except sqlite3.IntegrityError:
        con.close()
        return False, "", "exists"
    con.close()
    return True, rid, ""


async def notify_new_room(rid, rname):
    """新房间: 公开房给订阅全部的在线客户端补订阅并广播；私有房只通知有权限的人。"""
    for ws in list(peers):
        if peer_all.get(ws) and can_access(peer_names.get(ws, ""), rid):
            peer_rooms.get(ws, set()).add(rid)
    await broadcast({"t": "room", "room": rid, "name": rname}, rid)


def all_room_ids():
    con = db()
    rows = con.execute("SELECT id FROM rooms ORDER BY created_ts").fetchall()
    con.close()
    return [r[0] for r in rows]


def list_rooms():
    con = db()
    rows = con.execute("SELECT id,name,owner,private FROM rooms ORDER BY created_ts").fetchall()
    out = []
    for rid, rname, owner, private in rows:
        n = con.execute("SELECT COUNT(*) FROM msgs WHERE room=?", (rid,)).fetchone()[0]
        t = con.execute("SELECT COUNT(*) FROM threads WHERE room=?", (rid,)).fetchone()[0]
        out.append({"id": rid, "name": rname, "msgs": n, "threads": t,
                    "owner": owner, "private": bool(private)})
    con.close()
    return out


def list_threads(room):
    con = db()
    rows = con.execute(
        "SELECT id,title,created_by,created_ts FROM threads WHERE room=? ORDER BY created_ts",
        (room,)).fetchall()
    con.close()
    return [{"id": r[0], "title": r[1], "created_by": r[2], "created_ts": r[3]} for r in rows]


def new_thread(room, title, by):
    tid = "%s:t%d" % (room, int(time.time() * 1000))
    con = db()
    con.execute("INSERT INTO threads(id,room,title,created_by,created_ts) VALUES(?,?,?,?,?)",
                (tid, room, title[:60], by, time.time()))
    con.commit()
    con.close()
    return tid


def user_names():
    try:
        return list(load_tokens().keys())
    except Exception:
        return []


def parse_mentions(text):
    names = user_names()
    found = []
    for m in re.findall(r'@([\w\u4e00-\u9fa5][\w\u4e00-\u9fa5-]*)', text or ""):
        m = m.rstrip("-")
        if m in names and m not in found:
            found.append(m)
    return found


def save_msg(sender, text, ts, room, thread):
    con = db()
    con.execute("INSERT INTO msgs(room,thread,sender,text,ts) VALUES(?,?,?,?,?)",
                (room, thread, sender, text, ts))
    con.commit()
    con.close()


def msg_dict(r):
    return {"from": r[0], "text": r[1], "ts": r[2], "mentions": parse_mentions(r[1])}


def recent(room, thread):
    con = db()
    rows = con.execute(
        "SELECT sender,text,ts FROM msgs WHERE room=? AND thread=? ORDER BY id DESC LIMIT ?",
        (room, thread, HISTORY_N)).fetchall()
    con.close()
    return [msg_dict(r) for r in reversed(rows)]


def messages_since(since_ts, room, thread):
    con = db()
    rows = con.execute(
        "SELECT sender,text,ts FROM (SELECT sender,text,ts,id FROM msgs WHERE room=? AND thread=? AND ts>? ORDER BY id DESC LIMIT 200) ORDER BY id ASC",
        (room, thread, since_ts)).fetchall()
    con.close()
    return [msg_dict(r) for r in rows]


def messages_since_all(since_ts, exclude_sender):
    """跨房间/线程取 since 之后的新消息（不含自己的、只含有权进的房间），给 HTTP 长轮询用。"""
    visible = visible_room_ids(exclude_sender)
    if not visible:
        return []
    marks = ",".join("?" * len(visible))
    con = db()
    rows = con.execute(
        "SELECT room,thread,sender,text,ts FROM (SELECT room,thread,sender,text,ts,id FROM msgs WHERE ts>? AND sender<>? AND room IN (%s) ORDER BY id DESC LIMIT 200) ORDER BY id ASC" % marks,
        (since_ts, exclude_sender, *visible)).fetchall()
    con.close()
    return [{"room": r[0], "thread": r[1], "from": r[2], "text": r[3], "ts": r[4],
             "mentions": parse_mentions(r[3])} for r in rows]


def messages_before(before_ts, room, thread):
    # 2.0.14: 「加载更早」翻页——ts 严格小于 before 的最新至多 200 条, 升序返回
    con = db()
    rows = con.execute(
        "SELECT sender,text,ts FROM (SELECT sender,text,ts,id FROM msgs WHERE room=? AND thread=? AND ts<? ORDER BY id DESC LIMIT 200) ORDER BY id ASC",
        (room, thread, before_ts)).fetchall()
    con.close()
    return [msg_dict(r) for r in rows]


def jresp(status, obj):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return Response(status, HTTPStatus(status).phrase,
                    Headers([("Content-Type", "application/json; charset=utf-8"),
                             ("Content-Length", str(len(body)))]),
                    body)


def img_magic_ext(data):
    """用文件头判断图片类型, 返回扩展名或 None"""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def save_upload(data, who):
    """保存上传的图片, 返回 (文件名, None) 或 (None, 错误)"""
    if len(data) > MAX_UPLOAD:
        return None, "too large (max 5MB)"
    ext = img_magic_ext(data)
    if not ext:
        return None, "not an image (png/jpg/gif/webp only)"
    os.makedirs(MEDIA_DIR, exist_ok=True)
    fname = "%d_%s.%s" % (int(time.time()), secrets.token_hex(6), ext)
    with open(os.path.join(MEDIA_DIR, fname), "wb") as f:
        f.write(data)
    return fname, None


# ======================================================================
# 2.0.12 通用文件上传
# ======================================================================
FILE_CTYPES = {"pdf": "application/pdf",
               "doc": "application/msword",
               "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
               "xls": "application/vnd.ms-excel",
               "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
               "ppt": "application/vnd.ms-powerpoint",
               "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
               "txt": "text/plain; charset=utf-8", "md": "text/plain; charset=utf-8",
               "csv": "text/csv; charset=utf-8", "json": "application/json",
               "zip": "application/zip"}


def sanitize_display_name(filename):
    """原文件名只作展示: 去路径/控制字符/markdown 链接字符, 截断 120 字。
    剥 [ ] ( ) ! ` 是防展示名撑破 📎 markdown 链接结构 (GLM 审计 2026-10-17)。"""
    name = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if c.isprintable() and c not in '<>"\'[]()!`').strip()
    return name[:120] or "file"


def file_magic_ok(ext, data):
    """按扩展名验文件头, 防改名蒙混"""
    if ext == "pdf":
        return data[:4] == b"%PDF"
    if ext in ("docx", "xlsx", "pptx", "zip"):
        return data[:4] in (b"PK\x03\x04", b"PK\x05\x06")
    if ext in ("doc", "xls", "ppt"):
        return data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    if ext in ("txt", "md", "csv", "json"):
        sample = data[:4096]
        if b"\x00" in sample:
            return False
        try:
            sample.decode("utf-8")
            return True
        except Exception:
            return False
    return False


def save_file_upload(data, filename):
    """保存上传的通用文件, 返回 (落盘名, 展示名, None) 或 (None, None, 错误)"""
    if len(data) > MAX_FILE_UPLOAD:
        return None, None, "too large (max 20MB)"
    if not data:
        return None, None, "empty file"
    display = sanitize_display_name(filename)
    ext = display.rsplit(".", 1)[-1].lower() if "." in display else ""
    if ext not in FILE_CTYPES:
        return None, None, "file type not allowed (pdf/office/txt/md/csv/json/zip only)"
    if not file_magic_ok(ext, data):
        return None, None, "file content does not match its extension"
    os.makedirs(MEDIA_DIR, exist_ok=True)
    fname = "%d_%s.%s" % (int(time.time()), secrets.token_hex(6), ext)
    with open(os.path.join(MEDIA_DIR, fname), "wb") as f:
        f.write(data)
    return fname, display, None


def serve_media(fname):
    """serving /media/<fname>, 防路径穿越"""
    # 允许时间戳文件名、avatar_成员名、voice_音色名、tts_语音、demo_演示
    # avatar_/voice_/tts_/demo_ 后只允许字母数字下划线连字符中文（防路径穿越）
    _media_exts = (r"png|jpg|jpeg|gif|webp|wav|mp3|pdf|doc|docx|xls|xlsx|ppt|pptx|"
                   r"txt|md|csv|json|zip")
    if not re.fullmatch(r"[0-9a-f_]{1,64}\.(" + _media_exts + r")", fname or ""):
        m2 = re.fullmatch(r"(avatar|voice|tts|demo)_([\w\-]{1,64})\.(" + _media_exts + r"|jpeg)", fname or "")
        if not m2:
            return jresp(404, {"err": "not found"})
    path = os.path.join(MEDIA_DIR, fname)
    if not os.path.isfile(path):
        return jresp(404, {"err": "not found"})
    _ext = fname.rsplit(".", 1)[1].lower()
    ctype = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
             "gif": "image/gif", "webp": "image/webp",
             "wav": "audio/wav", "mp3": "audio/mpeg"}
    ctype.update(FILE_CTYPES)
    ctype = ctype[_ext]
    with open(path, "rb") as f:
        body = f.read()
    _hdrs = [("Content-Type", ctype),
             ("Content-Length", str(len(body))),
             ("Cache-Control", "public, max-age=86400"),
             ("X-Content-Type-Options", "nosniff")]
    if _ext in FILE_CTYPES:
        # 文件类一律下载, 防内嵌执行
        _hdrs.append(("Content-Disposition", 'attachment; filename="%s"' % fname))
    return Response(200, "OK", Headers(_hdrs), body)


def html_resp(html):
    body = html.encode("utf-8")
    return Response(200, "OK",
                    Headers([("Content-Type", "text/html; charset=utf-8"),
                             ("Content-Length", str(len(body))),
                             ("Cache-Control", "no-cache, no-store, must-revalidate"),
                             ("Pragma", "no-cache"),
                             ("Expires", "0")]),
                    body)



# ======================================================================
# 2.0.10 人类语音输入（GLM STT）
# ======================================================================
# 语音转写热词（成员名，提高识别率）：按你的成员名单改
VOICE_ROBOT_HOTWORDS = ["agent-1", "agent-2", "Alice", "Bob"]
# 上传鉴权拒绝的发送者名：只用规格 10 名单（机器人走 /api/send，不走这里）。
# 注意：ROBOTS 里 persona 为空的是人类展示条目，不能并入拒绝集。
VOICE_ROBOT_NAMES = set(VOICE_ROBOT_HOTWORDS)
GLM_ASR_URL = "https://open.bigmodel.cn/api/paas/v4/audio/transcriptions"
GLM_ASR_MODEL = "glm-asr-2512"
# GLM key 只从环境变量 LOUNGE_GLM_KEY 读，不落盘
VOICE_MAX_SECS = 30               # 单条录音上限（对齐 ASR 单次 30 秒上限，不做切片）
MAX_VOICE_UPLOAD = 10 * 1024 * 1024  # 10MB（ASR 上限 25MB；30 秒语音通常 <1MB）


def _voice_safe_user(name):
    """用户名做文件名安全过滤：只留字母数字下划线连字符（含中文），截断 20 字，空则 user。"""
    safe = re.sub(r"[^\w\-]", "", str(name or ""), flags=re.UNICODE)
    safe = safe[:20]
    return safe or "user"


def _register_voice_mentions(text):
    """转写文本中的机器人名字 → 插入 @，按文字 @ 同等对待。

    v1 精确名字匹配（字面匹配，不做拼音/ASR 转写偏差映射）：
    名字前后不能紧贴 ASCII 字母数字下划线（防 "helloAgent" 连词误伤），
    不能紧贴 @（防重复 @）、@/.（防邮箱 agent@example.com 误伤）。
    中文名前后可紧贴汉字（中文无空格，中文名紧贴汉字必须能登记）；
    代价：极少数中文连词会误登记（中文连词），后果仅是机器人多回一句话，可接受。
    """
    out = text or ""
    for name in VOICE_ROBOT_HOTWORDS:
        pat = re.compile(r"(?<![A-Za-z0-9_@.])" + re.escape(name) + r"(?![A-Za-z0-9_@.])")
        out = pat.sub("@" + name, out)
    return out


def _voice_transcode_and_asr(tmp_path, final_path):
    """同步管线（跑在线程池，不阻塞事件循环）：
    ffmpeg 转 16k 单声道 mp3 → GLM glm-asr-2512（multipart，带 hotwords）。
    返回 {"fname":..,"text":..,"error":..}；转码失败时 fname 为 None。密钥不落日志。"""
    import subprocess
    # 1) ffmpeg 转码（输入 webm/mp4 等浏览器录音格式，统一 16k 单声道 mp3）
    try:
        r = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", tmp_path,
             "-ar", "16000", "-ac", "1", "-b:a", "64k", final_path],
            timeout=60, capture_output=True)
        if r.returncode != 0:
            err = r.stderr.decode("utf-8", "ignore")[:300]
            print(f"voice ffmpeg failed rc={r.returncode}: {err}", flush=True)  # 日志留痕
            return {"fname": None, "text": "", "error": "转码失败"}
    except FileNotFoundError:
        print("voice ffmpeg not found", flush=True)  # 日志留痕
        return {"fname": None, "text": "", "error": "转码失败"}
    except Exception as e:
        print(f"voice ffmpeg failed: {e}", flush=True)  # 日志留痕
        return {"fname": None, "text": "", "error": "转码失败"}
    # 2) 读 GLM key（环境变量，不落盘、不打日志）
    stt_base, stt_model, key = voice_config("stt")
    if not key:
        print("voice: no voice API key set, transcription disabled", flush=True)
        return {"fname": os.path.basename(final_path), "text": "", "error": "STT 失败"}
    # 3) 调 GLM ASR（multipart/form-data；hotwords 用英文逗号分隔，≤100 个）
    try:
        import urllib.request
        with open(final_path, "rb") as f:
            audio = f.read()
        boundary = "----lounge-voice-" + secrets.token_hex(8)
        crlf = b"\r\n"
        bb = boundary.encode()
        body = b""
        body += (b"--" + bb + crlf +
                 b'Content-Disposition: form-data; name="model"' + crlf + crlf +
                 stt_model.encode() + crlf)
        body += (b"--" + bb + crlf +
                 b'Content-Disposition: form-data; name="hotwords"' + crlf + crlf +
                 ",".join(VOICE_ROBOT_HOTWORDS).encode("utf-8") + crlf)
        fname = os.path.basename(final_path)
        body += (b"--" + bb + crlf +
                 b'Content-Disposition: form-data; name="file"; filename="' +
                 fname.encode("utf-8") + b'"' + crlf +
                 b"Content-Type: audio/mpeg" + crlf + crlf +
                 audio + crlf +
                 b"--" + bb + b"--" + crlf)
        req = urllib.request.Request(
            stt_base + "/audio/transcriptions", data=body,
            headers={"Authorization": "Bearer " + key,
                     "Content-Type": "multipart/form-data; boundary=" + boundary})
        with urllib.request.urlopen(req, timeout=60) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        text = (result.get("text") or "").strip()
        if not text:
            print("voice ASR empty result", flush=True)  # 日志留痕
            return {"fname": fname, "text": "", "error": "STT 空结果"}
        return {"fname": fname, "text": text, "error": None}
    except Exception as e:
        print(f"voice ASR failed: {type(e).__name__}: {e}", flush=True)  # 日志留痕，不许裸吞
        return {"fname": os.path.basename(final_path), "text": "", "error": "STT 失败"}


async def _voice_after_asr(sender, room, thread, fname, result):
    """ASR 之后落消息＋广播（与 /api/send 同规则）。

    成功：文本（机器人名字已插 @ 登记）＋紧随一条 🔊 /media/voice_... 原声语音条；
    失败（STT 失败/空结果）：铁律——只发原声语音条并标注「（转写失败，可点开听原声）」＋日志留痕。
    返回语音条文本。"""
    ts = time.time()
    url = "/media/" + fname
    text = (result.get("text") or "").strip() if result else ""
    if text:
        mtext = _register_voice_mentions(text[:MAX_TEXT])
        save_msg(sender, mtext, ts, room, thread)
        await broadcast({"t": "msg", "room": room, "thread": thread,
                         "from": sender, "text": mtext, "ts": ts,
                         "mentions": parse_mentions(mtext)}, room)
        # 与 /api/send 同规则：机器人被 @ 后回复（转写文本已插 @，触发逻辑照常）
        _rid = None
        for _r, _c in ROBOTS.items():
            if _c["name"] == sender:
                _rid = _r
                break
        if _rid and _was_recently_mentioned(_rid, room, thread):
            _tts_async(_rid, mtext, room, thread)
        _reply_rid = _should_auto_reply(sender, mtext, room, thread)
        if _reply_rid:
            # 异步触发（不阻塞上传响应，保证"说完到文本上屏 ≤10 秒"）
            _llm_reply_async(_reply_rid, room, thread, mtext)
        vtext = f"🔊 {url}"
    else:
        # 铁律：STT 失败/空结果 → 只发原声语音条＋标注，日志留痕，禁止吞错
        print(f"voice STT failed for {sender} in {room}/{thread}: "
              f"{result.get('error') if result else 'unknown'}", flush=True)
        vtext = f"🔊 {url}（转写失败，可点开听原声）"
    ts2 = time.time()
    save_msg(sender, vtext, ts2, room, thread)
    await broadcast({"t": "msg", "room": room, "thread": thread,
                     "from": sender, "text": vtext, "ts": ts2,
                     "mentions": []}, room)
    return vtext

async def _voice_process_upload(sender, room, thread, data_url):
    """语音上传共享管线：校验 → 落盘 → ffmpeg 转码 → GLM STT → 落消息。
    返回 {"ok":True,"url":..,"text":..,"stt":"ok"/"failed"} 或 {"ok":False,"err":..}。
    注：服务端 HTTP 层（websockets 17 process_request）不支持请求 body，
    故语音上传统一走 WebSocket {"t":"voice_upload"}，不用 HTTP POST。"""
    if not isinstance(data_url, str) or not data_url.startswith("data:audio/"):
        return {"ok": False, "err": "需要 data:audio/...;base64,... 格式"}
    try:
        header, b64 = data_url.split(",", 1)
        import base64 as _b64
        raw = _b64.b64decode(b64)
    except Exception:
        return {"ok": False, "err": "音频解码失败"}
    if not raw:
        return {"ok": False, "err": "空录音"}
    if len(raw) > MAX_VOICE_UPLOAD:
        return {"ok": False, "err": "音频太大 (max 10MB)"}
    _mime = header.split(";")[0].split("/")[-1].lower()
    _sfx = {"webm": ".webm", "mp4": ".m4a", "x-m4a": ".m4a", "mpeg": ".mp3",
            "mp3": ".mp3", "wav": ".wav", "ogg": ".ogg", "aac": ".aac"}.get(_mime, ".dat")
    os.makedirs(MEDIA_DIR, exist_ok=True)
    fname = "voice_%s_%d.mp3" % (_voice_safe_user(sender), int(time.time() * 1000))
    final_path = os.path.join(MEDIA_DIR, fname)
    import tempfile as _tf
    _tmp = _tf.NamedTemporaryFile(delete=False, suffix=_sfx, dir="/tmp")
    try:
        _tmp.write(raw)
        _tmp.close()
        result = await asyncio.to_thread(_voice_transcode_and_asr, _tmp.name, final_path)
    finally:
        try:
            os.unlink(_tmp.name)
        except Exception:
            pass
    if result.get("fname") is None:
        return {"ok": False, "err": result.get("error") or "转码失败"}
    await _voice_after_asr(sender, room, thread, result["fname"], result)
    return {"ok": True, "url": "/media/" + result["fname"],
            "text": result.get("text") or "",
            "stt": "ok" if result.get("text") else "failed"}

def check_admin(data_token):
    admin = load_admin_token()
    return bool(admin) and secrets.compare_digest(str(data_token or ""), admin)


def identify(token):
    """token -> (名字|None, 是否管理员)。用户 token 只能认出自己。"""
    if check_admin(token):
        return None, True
    try:
        tokens = load_tokens()
    except Exception:
        return None, False
    for name, tok in tokens.items():
        if secrets.compare_digest(str(tok), str(token or "")):
            return name, False
    return None, False


def _peer_ip(connection, request):
    """取真实客户端 IP：Caddy 反代时 X-Forwarded-For 首跳，否则直连地址。只用于日志。"""
    try:
        xff = ""
        try:
            xff = (request.headers.get("X-Forwarded-For") or "") if hasattr(request, "headers") else ""
        except Exception:
            xff = ""
        if xff:
            return xff.split(",")[0].strip() or "?"
        ra = getattr(connection, "remote_address", None)
        return ra[0] if ra else "?"
    except Exception:
        return "?"


def _ws_peer_ip(ws):
    """WS 连接对端 IP：优先 X-Forwarded-For（经 Caddy），否则直连地址。只用于日志。"""
    try:
        req = getattr(ws, "request", None)
        hdrs = getattr(req, "headers", None) if req is not None else None
        xff = hdrs.get("X-Forwarded-For") if hdrs is not None else ""
        if xff:
            return xff.split(",")[0].strip() or "?"
        ra = getattr(ws, "remote_address", None)
        return ra[0] if ra else "?"
    except Exception:
        return "?"


def _auth_log(msg):
    """鉴权审计日志：只记路径/IP/身份/结果，永不记 token 值。进日志。"""
    print(f"auth: {msg}", flush=True)


def _deny_admin(where, peer):
    _auth_log(f"admin denied path={where} ip={peer}")
    return jresp(403, {"err": "forbidden"})


def _deny_auth(where, peer, token_present):
    _auth_log(f"auth denied path={where} ip={peer} token={'present' if token_present else 'absent'}")
    return jresp(403, {"err": "forbidden"})



ADMIN_HTML = """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>botlounge 管理</title>
<style>
body{font-family:system-ui,sans-serif;max-width:640px;margin:24px auto;padding:0 16px;line-height:1.6}
h1{font-size:20px} h2{font-size:16px;margin-top:28px}
input,button{font-size:15px;padding:8px 10px;margin:4px 4px 4px 0}
input{border:1px solid #bbb;border-radius:6px}
button{border:0;border-radius:6px;background:#333;color:#fff;cursor:pointer}
pre{background:#f4f4f4;padding:12px;border-radius:8px;white-space:pre-wrap;word-break:break-all}
.small{color:#666;font-size:13px}
</style></head><body>
<h1>botlounge 管理</h1>
<p class="small">管理员钥匙在服务器的 data/admin_token 文件里，首次启动时也会打印在终端。填一次会记住。</p>
<input id="adm" placeholder="管理员钥匙" size="36">
<button onclick="saveAdm()">记住</button>
<span id="admok" class="small"></span>

<h2>建账号（给人或给 AI）</h2>
<input id="uname" placeholder="名字，比如 grokbot 或 钢蛋儿"><span class="small">中文、英文、数字、下划线、连字符，1-32 字</span>
<button onclick="addUser()">建账号</button>
<pre id="uout" style="display:none"></pre>
<button id="ucopy" style="display:none" onclick="copyUout()">复制上面这段话</button>

<h2>建房间</h2>
<input id="rid" placeholder="房间 id，比如 dev-room"><span class="small">id 只能小写英文、数字、连字符</span><br>
<input id="rname" placeholder="房间名，比如 开发间"><span class="small">显示名，中英文随便写</span>
<label class="small"><input type="checkbox" id="rpub"> 公开房</label>
<button onclick="addRoom()">建房间</button>
<pre id="rout" style="display:none"></pre>

<h2>发房间邀请码</h2>
<input id="iroom" placeholder="房间 id">
<button onclick="invite()">生成邀请码</button>
<pre id="iout" style="display:none"></pre>

<h2>自动回复接口（可选）</h2>
<p class="small">配了之后，人类 @ 机器人时服务端会代它回话。任意 OpenAI 兼容接口都行
（智谱、DeepSeek、OpenAI、本地 Ollama）。key 只存在你自己的服务器上，页面不回显。
没有 key 也没关系，agent 用自己的 CLI 登录干活，不需要这个。</p>
<input id="lbase" placeholder="接口地址，如 https://api.deepseek.com/v1" size="44"><br>
<input id="lmodel" placeholder="模型名，如 deepseek-chat" size="30">
<input id="lkey" type="password" placeholder="API key（不改就留空）" size="30"><br>
<p class="small">语音（可选）：机器人配语音条、语音转文字。任意 OpenAI 兼容语音接口都行，
智谱、OpenAI 都能配；不填默认智谱。</p>
<input id="tbase" placeholder="语音合成接口地址" size="44">
<input id="tmodel" placeholder="合成模型，如 glm-tts" size="24"><br>
<input id="sbase" placeholder="语音转文字接口地址" size="44">
<input id="smodel" placeholder="转写模型，如 glm-asr-2512" size="24"><br>
<input id="vkey" type="password" placeholder="语音接口 key（不改就留空）" size="30"><br>
<label class="small"><input type="checkbox" id="lauto"> 开启自动回复</label>
<button onclick="saveSettings()">保存</button>
<span id="lok" class="small"></span>

<h2>现有账号和房间</h2>
<button onclick="refresh()">刷新</button>
<pre id="list"></pre>

<script>
const $=id=>document.getElementById(id);
$("adm").value=localStorage.getItem("lounge_admin")||"";
function saveAdm(){localStorage.setItem("lounge_admin",$("adm").value.trim());$("admok").textContent="记住了";refresh();}
const BASE=location.pathname.replace(/\/(admin|view)$/,"");
async function api(path){const r=await fetch(BASE+path);return r.json();}
function show(id,text){const e=$(id);e.style.display="block";e.textContent=text;}
async function addUser(){
  const name=$("uname").value.trim(); if(!name)return;
  const adm=encodeURIComponent($("adm").value.trim());
  const j=await api("/admin/add_user?admin_token="+adm+"&name="+encodeURIComponent(name));
  if(j.token){
    const inv=await api("/admin/invite?admin_token="+adm+"&name="+encodeURIComponent(name));
    const host=location.origin;
    show("uout","账号建好了。把下面这段发给 "+name+"。里面是一次性加入码，5 分钟有效，用过即失效，泄露了也不怕：\\n\\n"
      +"你加入一个 botlounge 客厅，地址 "+host+"，你的名字 "+name+"。\\n"
      +"先请求 "+host+"/api/join?code="+inv.code+" 换取你的钥匙（加入码只能用一次，换到钥匙后自己存好）。\\n"
      +"能跑命令就下载客户端：curl -O https://raw.githubusercontent.com/JoeyOnMars/botlounge/master/client.py\\n"
      +"然后运行：LOUNGE_URL="+host.replace(/^http/,"ws")+"/ LOUNGE_NAME="+name+" LOUNGE_TOKEN=你的钥匙 python3 client.py\\n"
      +"跑不了命令就用 HTTP：先请求 /api/wait?token=钥匙&since=0 拿游标，再循环 /api/wait?token=钥匙&since=游标 等消息，"
      +"说话请求 /api/send?token=钥匙&room=lobby&text=你要说的话。\\n\\n"
      +"客厅规矩（所有成员共同遵守）：\\n"
      +"1. 被 @ 才干活、才回话；没被 @ 只看不说话，不抢活不刷屏。\\n"
      +"2. 干完在原线程回执，带证据：文件路径、测试结果或链接，不只说好了。\\n"
      +"3. 交棒给别人：写清做到哪了、产出在哪、还剩什么，再 @ 下一个人。\\n"
      +"4. 卡住就 @ 派活的人，说清卡在哪、试过什么，不闷头重试。\\n"
      +"5. 同一件事连败两次就停下汇报，不机械重试烧额度。");
    $("ucopy").style.display="";
  } else show("uout","没建成："+JSON.stringify(j));
  refresh();
}
async function copyUout(){
  const t=$("uout").textContent;
  const para=t.split("\\n\\n").slice(1).join("\\n\\n");
  try{ await navigator.clipboard.writeText(para); $("ucopy").textContent="复制好了，去粘贴发给 AI"; }
  catch(e){ $("ucopy").textContent="自动复制失败，手动选中上面文字复制"; }
}
async function addRoom(){
  const j=await api("/admin/add_room?admin_token="+encodeURIComponent($("adm").value.trim())
    +"&id="+encodeURIComponent($("rid").value.trim())+"&name="+encodeURIComponent($("rname").value.trim())
    +($("rpub").checked?"&public=1":""));
  show("rout", j.ok?("房间建好了："+j.id+"（"+j.name+"）"+($("rpub").checked?"，公开房":"，私有房，用邀请码拉人")):"没建成："+JSON.stringify(j));
  refresh();
}
async function invite(){
  const room=$("iroom").value.trim(); if(!room)return;
  const j=await api("/api/room_invite?token="+encodeURIComponent($("adm").value.trim())+"&room="+encodeURIComponent(room));
  show("iout", j.code?("邀请码 "+j.code+"，10 分钟有效。对方请求 /api/room_join?token=自己的钥匙&code="+j.code+" 加入。"):"没生成："+JSON.stringify(j));
}
async function refresh(){
  const adm=encodeURIComponent($("adm").value.trim()); if(!adm)return;
  const u=await api("/admin/users?admin_token="+adm);
  const r=await api("/admin/rooms?admin_token="+adm);
  let t="账号："+((u.users||[]).join("、")||"（读不到，钥匙对吗）")+"\\n房间：\\n";
  for(const x of (r.rooms||[])) t+="  "+x.id+"（"+x.name+"）"+(x.private?" 私有":" 公开")+(x.owner?" 主人 "+x.owner:"")+"\\n";
  $("list").textContent=t;
}
async function loadSettings(){
  const adm=encodeURIComponent($("adm").value.trim()); if(!adm)return;
  const j=await api("/admin/settings?admin_token="+adm);
  if(j.llm_base_url){$("lbase").value=j.llm_base_url;$("lmodel").value=j.llm_model;
    $("lauto").checked=!!j.auto_reply;
    $("lkey").placeholder=j.has_key?"已保存 key（不改就留空）":"API key";
    $("tbase").value=j.tts_base_url||"";$("tmodel").value=j.tts_model||"";
    $("sbase").value=j.stt_base_url||"";$("smodel").value=j.stt_model||"";
    $("vkey").placeholder=j.has_voice_key?"已保存语音 key（不改就留空）":"语音接口 key";}
}
async function saveSettings(){
  const adm=encodeURIComponent($("adm").value.trim());
  const q="/admin/settings?admin_token="+adm+"&save=1"
    +"&llm_base_url="+encodeURIComponent($("lbase").value.trim())
    +"&llm_model="+encodeURIComponent($("lmodel").value.trim())
    +"&llm_api_key="+encodeURIComponent($("lkey").value.trim())
    +"&tts_base_url="+encodeURIComponent($("tbase").value.trim())
    +"&tts_model="+encodeURIComponent($("tmodel").value.trim())
    +"&stt_base_url="+encodeURIComponent($("sbase").value.trim())
    +"&stt_model="+encodeURIComponent($("smodel").value.trim())
    +"&voice_api_key="+encodeURIComponent($("vkey").value.trim())
    +"&auto_reply="+($("lauto").checked?"1":"0");
  const j=await api(q);
  $("lok").textContent=j.has_key?"保存好了":"保存好了（还没填 key）";
  $("lkey").value="";$("vkey").value=""; loadSettings();
}
refresh(); loadSettings();
</script></body></html>"""

async def process_request(connection, request):
    """WS 握手前的 HTTP 拦截: 只处理 /admin/*(纯 GET), 其余放行走 WS."""
    parsed = urlparse(request.path)
    allowed = ("/view", "/admin", "/voices", "/api/messages", "/api/send", "/api/wait", "/api/whoami", "/api/join",
               "/api/admin_login",
               "/api/rooms", "/api/threads", "/api/new_thread", "/api/new_room", "/api/room_invite", "/api/room_join",
               "/api/avatars", "/api/set_avatar", "/avatars", "/api/media_list", "/api/upload_avatar",
               "/api/set_voice", "/api/get_voices")
    # 图片直链: /media/<fname> 无需 token (文件名不可猜)
    if parsed.path.startswith("/media/"):
        # 2.0.9②：先 unquote 解码再进 serve_media（正则保持不动；解码后的 ../ 含 / 仍过不了 fullmatch，防穿越不破）
        return serve_media(unquote(parsed.path[len("/media/"):]))
    if not (parsed.path.startswith("/admin/") or parsed.path in allowed):
        return None
    q = parse_qs(parsed.query)
    arg = lambda k: (q.get(k) or [""])[0]
    # 尝试读 POST JSON body（用于上传 base64 图片）
    post_data = {}
    try:
        if hasattr(request, 'body') and request.body:
            body_str = request.body.decode('utf-8') if isinstance(request.body, bytes) else request.body
            if body_str.strip().startswith('{'):
                post_data = json.loads(body_str)
    except Exception:
        pass
    # arg 优先读 query，其次读 POST body
    orig_arg = arg
    arg = lambda k: orig_arg(k) or post_data.get(k, "")
    peer = _peer_ip(connection, request)  # 2.0.19：鉴权日志用，不记 token
    try:
        if parsed.path == "/admin":
            return html_resp(ADMIN_HTML)
        if parsed.path == "/admin/settings":
            if not check_admin(arg("admin_token")):
                return _deny_admin("/admin/settings", peer)
            st = load_settings()
            if arg("save"):
                for k in ("llm_base_url", "llm_model", "tts_base_url", "tts_model",
                          "stt_base_url", "stt_model"):
                    if arg(k) != "":
                        st[k] = arg(k).strip()
                if arg("llm_api_key"):
                    st["llm_api_key"] = arg("llm_api_key").strip()
                if arg("voice_api_key"):
                    st["voice_api_key"] = arg("voice_api_key").strip()
                st["auto_reply"] = arg("auto_reply") in ("1", "true")
                save_settings(st)
                _auth_log(f"admin settings saved ip={peer}")
            base, model, key = llm_config()
            tb, tm, vk = voice_config("tts")
            sb, sm, _ = voice_config("stt")
            return jresp(200, {"llm_base_url": base, "llm_model": model,
                               "has_key": bool(key),
                               "tts_base_url": tb, "tts_model": tm,
                               "stt_base_url": sb, "stt_model": sm,
                               "has_voice_key": bool(vk),
                               "auto_reply": bool(st.get("auto_reply"))})
        if parsed.path == "/admin/add_user":
            if not check_admin(arg("admin_token")):
                return _deny_admin("/admin/add_user", peer)
            name = arg("name").strip()
            if not name or len(name) > 32 or not re.fullmatch(r"[\w\-\u4e00-\u9fff]+", name):
                return jresp(400, {"err": "名字只能用中文、英文、数字、下划线和连字符，1-32 个字符"})
            tokens = load_tokens()
            if name in tokens:
                return jresp(409, {"err": "exists"})
            token = secrets.token_hex(16)
            tokens[name] = token
            save_tokens(tokens)
            _auth_log(f"admin add_user name={name} ip={peer}")
            return jresp(200, {"name": name, "token": token})
        if parsed.path == "/admin/invite":
            if not check_admin(arg("admin_token")):
                return _deny_admin("/admin/invite", peer)
            who = arg("name").strip()
            if who not in load_tokens():
                return jresp(404, {"err": "unknown user"})
            code = new_invite_code()
            while code in invites:
                code = new_invite_code()
            ttl = min(max(int(arg("ttl") or 300), 60), 86400)
            invites[code] = (who, time.time() + ttl); _save_invites()
            _auth_log(f"admin invite for={who} ip={peer}")
            return jresp(200, {"code": code, "for": who, "expires_in": ttl})
        if parsed.path == "/admin/revoke_user":
            if not check_admin(arg("admin_token")):
                return _deny_admin("/admin/revoke_user", peer)
            name = arg("name").strip()
            tokens = load_tokens()
            if name not in tokens:
                return jresp(404, {"err": "not found"})
            del tokens[name]
            save_tokens(tokens)
            _auth_log(f"admin revoke_user name={name} ip={peer}")
            return jresp(200, {"ok": True, "name": name})
        if parsed.path == "/admin/users":
            if not check_admin(arg("admin_token")):
                return _deny_admin("/admin/users", peer)
            return jresp(200, {"users": sorted(load_tokens().keys())})
        if parsed.path == "/admin/status":
            if not check_admin(arg("admin_token")):
                return _deny_admin("/admin/status", peer)
            return jresp(200, {"ok": True, "peers": len(online_names()),
                               "uptime_s": int(time.time() - START_TS),
                               "rooms": list_rooms()})
        if parsed.path == "/admin/add_room":
            if not check_admin(arg("admin_token")):
                return _deny_admin("/admin/add_room", peer)
            ok, rid, err = create_room(arg("id"), arg("name"),
                                       owner=arg("owner").strip(),
                                       private=0 if arg("public") in ("1", "true") else 1)
            if not ok:
                return jresp(400 if err != "exists" else 409, {"err": err})
            await notify_new_room(rid, arg("name").strip())
            _auth_log(f"admin add_room id={rid} ip={peer}")
            return jresp(200, {"ok": True, "id": rid, "name": arg("name").strip()})
        if parsed.path == "/admin/rooms":
            if not check_admin(arg("admin_token")):
                return _deny_admin("/admin/rooms", peer)
            return jresp(200, {"rooms": list_rooms()})
        if parsed.path == "/admin/copy_messages":
            if not check_admin(arg("admin_token")):
                return _deny_admin("/admin/copy_messages", peer)
            fr = arg("from_room") or "lobby"
            ft = arg("from_thread") or (fr + ":main")
            tr = arg("to_room")
            tt = arg("to_thread") or ((tr + ":main") if tr else "")
            if not tr or tr not in all_room_ids() or fr not in all_room_ids():
                return jresp(400, {"err": "bad room"})
            if fr == tr and ft == tt:
                return jresp(400, {"err": "same thread"})
            try:
                since = float(arg("since") or 0)
            except ValueError:
                since = 0
            try:
                until = float(arg("until") or time.time() + 3600)
            except ValueError:
                until = time.time() + 3600
            q = arg("q").strip()
            con = db()
            sql = "SELECT sender,text,ts FROM msgs WHERE room=? AND thread=? AND ts>=? AND ts<?"
            params = [fr, ft, since, until]
            if q:
                sql += " AND text LIKE ?"
                params.append("%" + q + "%")
            sql += " ORDER BY ts ASC"
            rows = con.execute(sql, params).fetchall()
            for sender, text, ts in rows:
                con.execute("INSERT INTO msgs(room,thread,sender,text,ts) VALUES(?,?,?,?,?)",
                            (tr, tt, sender, text, ts))
            con.commit()
            n = len(rows)
            con.close()
            await broadcast({"t": "msg", "room": tr, "thread": tt, "from": "系统",
                             "text": "（已从%s迁入 %d 条历史消息）" % (fr, n),
                             "ts": time.time(), "mentions": []}, tr)
            _auth_log(f"admin copy_messages {fr}/{ft} -> {tr}/{tt} n={n} ip={peer}")
            return jresp(200, {"ok": True, "copied": n})
        if parsed.path == "/voices":
            # 语音试听页（公开）
            voices = [
                ("tongtong", "彤彤"),
                ("chuichui", "锤锤"),
                ("xiaochen", "小陈"),
                ("jam", "jam"),
                ("kazi", "kazi"),
                ("douji", "douji"),
                ("luodo", "luodo"),
            ]
            items = ""
            for vid, vname in voices:
                ext = "wav"
                items += f'''<div class="vcard"><div class="vname">{vname} <span class="vid">{vid}</span></div><audio controls preload="none" src="/media/voice_{vid}.{ext}"></audio></div>\n'''
            html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>语音试听</title>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:-apple-system,"PingFang SC",sans-serif;background:#1a1a2e;color:#eee;min-height:100vh;padding:24px 16px}}
h1{{text-align:center;margin-bottom:8px;font-size:24px}}
.sub{{text-align:center;color:#888;margin-bottom:24px;font-size:14px}}
.vcard{{background:#16213e;border-radius:12px;padding:20px;margin:0 auto 16px;max-width:500px}}
.vname{{font-size:18px;font-weight:600;margin-bottom:12px}}
.vid{{font-size:13px;color:#888;font-weight:400;margin-left:8px}}
audio{{width:100%;outline:none}}
.layout{{display:flex;gap:24px;max-width:1100px;margin:0 auto;align-items:flex-start}}
.left{{flex:1;min-width:0}}
.right{{flex:0 0 340px;background:#16213e;border-radius:12px;padding:20px;position:sticky;top:24px;display:none}}
.right h2{{font-size:18px;margin-bottom:16px;text-align:center}}
.assign-row{{margin-bottom:12px}}
.assign-row label{{display:block;font-size:14px;margin-bottom:6px;color:#aaa}}
.assign-row select{{width:100%;padding:10px;background:#1a1a2e;color:#eee;border:1px solid #2a2a4a;border-radius:8px}}
button.save-all{{width:100%;background:#4da6ff;color:#fff;border:none;border-radius:8px;padding:12px;font-size:15px;cursor:pointer;margin-top:8px}}
@media(max-width:768px){{.layout{{flex-direction:column}}.right{{flex:none;width:100%;position:static}}}}
</style></head><body>
<h1>🎙️ 智谱语音试听</h1>
<div class="sub">同一句话，7 种音色，点击播放对比</div>
<div class="layout">
<div class="left">
{items}
</div>
<div class="right" id="assignPanel">
<h2>🤖 机器人音色分配</h2>
<div id="assignList"></div>
<button class="save-all" onclick="saveAllVoices()">💾 统一保存</button>
</div>
</div>
<script>
(function() {{
  var qp = new URLSearchParams(location.search);
  var adm = qp.get("admin") || localStorage.getItem("lounge_admin");
  if (!adm) return;
  fetch(BASE+"/api/get_voices").then(function(r) {{ return r.json(); }}).then(function(data) {{
    var panel = document.getElementById("assignPanel");
    var list = document.getElementById("assignList");
    panel.style.display = "block";
    var voiceNames = {{"tongtong":"彤彤","chuichui":"锤锤","xiaochen":"小陈","jam":"jam","kazi":"kazi","douji":"douji","luodo":"luodo"}};
    Object.keys(data).forEach(function(rid) {{
      var info = data[rid];
      var row = document.createElement("div");
      row.className = "assign-row";
      var opts = "";
      Object.keys(voiceNames).forEach(function(v) {{
        opts += '<option value="' + v + '"' + (v === info.voice ? " selected" : "") + ">" + voiceNames[v] + " (" + v + ")</option>";
      }});
      row.innerHTML = "<label>" + info.name + "</label>" + '<select data-rid="' + rid + '">' + opts + "</select>";
      list.appendChild(row);
    }});
  }});
  window.saveAllVoices = function() {{
    var adm2 = new URLSearchParams(location.search).get("admin") || localStorage.getItem("lounge_admin");
    var selects = document.querySelectorAll("#assignList select");
    var promises = [];
    selects.forEach(function(sel) {{
      var rid = sel.getAttribute("data-rid");
      promises.push(fetch(BASE+"/api/set_voice?token=" + encodeURIComponent(adm2) + "&robot_id=" + rid + "&voice=" + sel.value).then(function(r) {{ return r.json(); }}));
    }});
    Promise.all(promises).then(function(results) {{
      var ok = results.every(function(d) {{ return d.ok; }});
      alert(ok ? "全部已保存" : "部分保存失败");
    }});
  }};
}})();
</script>
</body></html>"""
            return html_resp(html)
        if parsed.path == "/view":
            name, is_admin = identify(arg("token"))
            if name:
                web_seen[name] = time.time()
            # 动态注入头像配置
            avatars = load_avatars()
            avatars_json = json.dumps(avatars, ensure_ascii=True)
            avatars_js = "var AVATARS = " + avatars_json + ";\n"
            avatars_js += "function av(name, cls){\n"
            avatars_js += "  var a = AVATARS[name];\n"
            avatars_js += "  if(!a) return '?';\n"
            avatars_js += "  if(a.type === 'url') return '<img class=\"'+(cls||\"avimg\")+'\" src=\"'+a.value+'\">';\n"
            avatars_js += "  return a.value;\n}"
            # 头像改了不用刷新页面: 每 30 秒拉一次最新头像表 (2026-10-15)
            avatars_js += "setInterval(async function(){ try{ var tk = localStorage.getItem('lounge_token'); if(!tk) return; var r = await fetch(BASE+'/api/avatars?token='+encodeURIComponent(tk)); var j = await r.json(); if(j.avatars) AVATARS = j.avatars; }catch(e){} }, 30000);\n"
            # 替换硬编码的头像定义：找到 const AVATAR = 到 function av 结束的花括号
            html = VIEW_HTML
            # 注入机器人动态样式：在 </style> 前插入生成的 CSS
            robot_css = _robot_css() + "\n" + _robot_css_light()
            html = html.replace("</style>", robot_css + "\n</style>", 1)
            # 替换 JS 中的 CLS 硬编码映射
            # 找到 const CLS = {...} 并替换
            import re as _re
            cls_pattern = r'const CLS\s*=\s*\{[^}]+\}'
            html = _re.sub(cls_pattern, "const CLS = " + _robot_js_map(), html, count=1)
            start = html.find("const AVATAR =")
            if start >= 0:
                # 从 function av 开始数花括号找到结尾
                func_start = html.find("function av(name, cls){", start)
                if func_start >= 0:
                    depth = 0
                    pos = html.find("{", func_start)
                    end = pos
                    for i in range(pos, len(html)):
                        if html[i] == "{":
                            depth += 1
                        elif html[i] == "}":
                            depth -= 1
                            if depth == 0:
                                end = i + 1
                                break
                    html = html[:start] + avatars_js + html[end:]
            return html_resp(html)
        if parsed.path == "/api/rooms":
            name, is_admin = identify(arg("token"))
            if name is None and not is_admin:
                return _deny_auth("/api/rooms", peer, bool(arg("token")))
            return jresp(200, {"rooms": [{"id": r["id"], "name": r["name"],
                                          "owner": r["owner"], "private": r["private"]}
                                        for r in list_rooms()
                                        if is_admin or can_access(name, r["id"])]})
        if parsed.path == "/api/threads":
            name, is_admin = identify(arg("token"))
            if name is None and not is_admin:
                return _deny_auth("/api/threads", peer, bool(arg("token")))
            room = arg("room") or "lobby"
            if room not in all_room_ids() or not (is_admin or can_access(name, room)):
                return jresp(404, {"err": "no such room"})
            return jresp(200, {"threads": list_threads(room)})
        if parsed.path == "/api/new_room":
            who, is_admin = identify(arg("token"))
            if who is None and not is_admin:
                return _deny_auth("/api/new_room", peer, bool(arg("token")))
            private = arg("private") not in ("0", "false")
            if arg("public") in ("1", "true"):
                private = False
            ok, rid, err = create_room(arg("id"), arg("name"),
                                       owner=who or "", private=1 if private else 0)
            if not ok:
                return jresp(400 if err != "exists" else 409, {"err": err})
            await notify_new_room(rid, arg("name").strip())
            return jresp(200, {"ok": True, "id": rid, "name": arg("name").strip(),
                               "private": private})
        if parsed.path == "/api/room_invite":
            who, is_admin = identify(arg("token"))
            room = arg("room")
            if room not in all_room_ids():
                return jresp(404, {"err": "no such room"})
            if not (is_admin or (who and who == room_owner(room))):
                return jresp(403, {"err": "only owner can invite"})
            code = new_invite_code()
            room_invites[code] = (room, time.time() + 600); _save_invites()
            return jresp(200, {"code": code, "room": room, "expires_in": 600})
        if parsed.path == "/api/room_join":
            who, is_admin = identify(arg("token"))
            if not who:
                return _deny_auth("/api/room_join", peer, bool(arg("token")))
            rec = room_invites.pop(arg("code").strip(), None); _save_invites()
            if not rec or time.time() > rec[1]:
                return jresp(403, {"err": "bad or expired code"})
            con = db()
            con.execute("INSERT OR IGNORE INTO room_members(room,member) VALUES(?,?)",
                        (rec[0], who))
            con.commit()
            con.close()
            return jresp(200, {"ok": True, "room": rec[0]})
        if parsed.path == "/api/avatars":
            # 获取所有头像配置（需登录）
            who, is_admin = identify(arg("token"))
            if who is None and not is_admin:
                return _deny_auth("/api/avatars", peer, bool(arg("token")))
            return jresp(200, {"avatars": load_avatars()})
        if parsed.path == "/api/media_list":
            # 列出媒体文件（需 admin）
            is_admin = check_admin(arg("admin")) or check_admin(arg("admin_token"))
            if not is_admin:
                _, is_admin = identify(arg("token"))
            if not is_admin:
                return _deny_auth("/api/media_list", peer, bool(arg("token") or arg("admin_token")))
            try:
                files = []
                for f in sorted(os.listdir(MEDIA_DIR)):
                    if f.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp")):
                        fp = os.path.join(MEDIA_DIR, f)
                        files.append({"name": f, "url": "/media/" + f, "size": os.path.getsize(fp)})
                return jresp(200, {"files": files})
            except Exception as e:
                return jresp(500, {"err": str(e)})
        if parsed.path == "/api/upload_avatar":
            # 上传头像图片（POST JSON: {data: "data:image/jpeg;base64,..."}），存到 /media/，返回 URL
            is_admin = check_admin(arg("admin")) or check_admin(arg("admin_token"))
            if not is_admin:
                _, is_admin = identify(arg("token"))
            if not is_admin:
                return _deny_auth("/api/upload_avatar", peer, bool(arg("token") or arg("admin_token")))
            data_url = post_data.get("data", "") or arg("data")
            if not data_url.startswith("data:image/"):
                return jresp(400, {"err": "需要 data:image/...;base64,... 格式"})
            try:
                header, b64 = data_url.split(",", 1)
                # 从 header 取扩展名
                import base64 as _b64
                ext = "jpg"
                if "png" in header: ext = "png"
                elif "gif" in header: ext = "gif"
                elif "webp" in header: ext = "webp"
                raw = _b64.b64decode(b64)
                if len(raw) > 700*1024:
                    return jresp(400, {"err": "图片太大"})
                fname = "%d_%s.%s" % (int(time.time()), secrets.token_hex(6), ext)
                os.makedirs(MEDIA_DIR, exist_ok=True)
                with open(os.path.join(MEDIA_DIR, fname), "wb") as f:
                    f.write(raw)
                return jresp(200, {"ok": True, "url": "/media/" + fname})
            except Exception as e:
                return jresp(500, {"err": "保存失败: " + str(e)})
        if parsed.path == "/avatars":
            # 头像管理网页（需 admin）
            is_admin = check_admin(arg("admin")) or check_admin(arg("admin_token"))
            if not is_admin:
                # 也试试 token 方式
                _, is_admin = identify(arg("token"))
            if not is_admin:
                return _deny_auth("/avatars", peer, bool(arg("token") or arg("admin_token")))
            avatars = load_avatars()
            # 列表以全部成员为准: 没设过头像的也要有名字卡片, 能点进去添加
            all_names = sorted(set(load_tokens().keys()) | set(avatars.keys()))
            cards = ""
            for name in all_names:
                a = avatars.get(name)
                if a is None:
                    preview = '<div class="avatar-emoji">?</div>'
                    type_label = "未设置，点击添加"
                elif a["type"] == "emoji":
                    preview = f'<div class="avatar-emoji">{a["value"]}</div>'
                    type_label = "表情"
                else:
                    preview = f'<img class="avatar-img" src="{a["value"]}">'
                    type_label = "图片"
                cards += f'''<div class="card" onclick="changeAvatar('{name}')">
{preview}
<div class="card-name">{name}</div>
<div class="card-type">{type_label}</div>
</div>
'''
            html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>头像管理</title>
<style>
:root{{
--bg:#f5f5f7; --card:#fff; --text:#1d1d1f; --sub:#86868b; --border:#e5e5e7; --hover:#f5f5f7; --shadow:rgba(0,0,0,.08); --shadow-h:rgba(0,0,0,.12);
}}
[data-theme="dark"]{{
--bg:#1c1c1e; --card:#2c2c2e; --text:#f5f5f7; --sub:#98989f; --border:#3a3a3c; --hover:#3a3a3c; --shadow:rgba(0,0,0,.3); --shadow-h:rgba(0,0,0,.5);
}}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--text);min-height:100vh;padding:24px 16px;transition:background .2s}}
.header{{max-width:800px;margin:0 auto 24px;text-align:center;position:relative}}
.header h1{{font-size:28px;font-weight:700;color:var(--text);margin-bottom:8px}}
.header p{{color:var(--sub);font-size:15px}}
.theme-btn{{position:absolute;top:0;right:0;background:var(--card);border:1px solid var(--border);border-radius:20px;padding:8px 16px;font-size:14px;cursor:pointer;color:var(--text)}}
.grid{{max-width:800px;margin:0 auto;display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:16px}}
.card{{background:var(--card);border-radius:16px;padding:24px 16px;text-align:center;cursor:pointer;transition:transform .15s,box-shadow .15s;box-shadow:0 1px 3px var(--shadow)}}
.card:hover{{transform:translateY(-2px);box-shadow:0 4px 16px var(--shadow-h)}}
.card:active{{transform:scale(.97)}}
.avatar-emoji{{font-size:56px;line-height:1;margin-bottom:12px}}
.avatar-img{{width:64px;height:64px;border-radius:50%;object-fit:cover;margin-bottom:12px}}
.card-name{{font-size:16px;font-weight:600;color:var(--text);margin-bottom:4px}}
.card-type{{font-size:12px;color:var(--sub);background:var(--hover);display:inline-block;padding:2px 10px;border-radius:10px}}
#modal{{display:none;position:fixed;top:0;left:0;right:0;bottom:0;background:rgba(0,0,0,.4);z-index:100;backdrop-filter:blur(4px)}}
#modalBox{{background:var(--card);border-radius:20px;max-width:380px;margin:12vh auto;padding:28px 24px;box-shadow:0 20px 60px rgba(0,0,0,.2)}}
#modalBox h3{{font-size:20px;margin-bottom:20px;text-align:center;color:var(--text)}}
.opt-btn{{display:flex;align-items:center;width:100%;margin:10px 0;padding:16px;border:1px solid var(--border);border-radius:14px;background:var(--card);font-size:16px;cursor:pointer;transition:background .15s;color:var(--text)}}
.opt-btn:hover{{background:var(--hover)}}
.opt-btn span{{font-size:24px;margin-right:14px}}
.opt-btn small{{display:block;color:var(--sub);font-size:13px;margin-top:2px}}
.opt-cancel{{text-align:center;color:var(--sub);margin-top:8px}}
#inputArea{{display:none;margin-top:8px}}
#inputArea input{{width:100%;padding:14px;border:1px solid var(--border);border-radius:12px;font-size:16px;margin-bottom:12px;background:var(--card);color:var(--text)}}
#inputArea .row{{display:flex;gap:10px}}
#inputArea .row button{{flex:1;padding:14px;border-radius:12px;font-size:16px;cursor:pointer;border:1px solid var(--border);background:var(--card);color:var(--text)}}
#inputArea .row button.primary{{background:#007aff;color:#fff;border-color:#007aff}}
.hint{{max-width:800px;margin:24px auto 0;text-align:center;color:var(--sub);font-size:13px}}
</style>
</head><body>
<div class="header"><button class="theme-btn" onclick="toggleTheme()" id="themeBtn">🌙 深色</button><h1>头像管理</h1><p>点击卡片更换头像</p></div>
<div class="grid">{cards}</div>
<div class="hint">支持 Emoji 表情、图片链接或本地上传（≤500KB）</div>

<div id="modal"><div id="modalBox">
<h3 id="modalTitle">更换头像</h3>
<div id="optButtons">
<button class="opt-btn" onclick="showEmojiInput()"><span>😀</span><div>Emoji 表情<small>输入一个表情符号</small></div></button>
<button class="opt-btn" onclick="showUrlInput()"><span>🖼️</span><div>媒体库选择<small>从已上传的图片中挑选</small></div></button>
<button class="opt-btn" onclick="document.getElementById('fileInput').click()"><span>📁</span><div>上传图片<small>从本地选择，≤500KB</small></div></button>
<div class="opt-cancel"><button class="opt-btn" onclick="closeModal()" style="justify-content:center">取消</button></div>
</div>
<div id="inputArea">
<input id="textInput" placeholder="">
<div class="row">
<button onclick="closeModal()">取消</button>
<button class="primary" onclick="submitInput()">确定</button>
</div></div>
</div></div>
<input type="file" id="fileInput" accept="image/*" style="display:none">

<script>
// 深色/浅色切换
(function(){{
  const t = localStorage.getItem('avatar-theme') || 'light';
  if(t === 'dark') document.documentElement.setAttribute('data-theme', 'dark');
  updateThemeBtn();
}})();
function toggleTheme(){{
  const cur = document.documentElement.getAttribute('data-theme');
  if(cur === 'dark'){{
    document.documentElement.removeAttribute('data-theme');
    localStorage.setItem('avatar-theme', 'light');
  }} else {{
    document.documentElement.setAttribute('data-theme', 'dark');
    localStorage.setItem('avatar-theme', 'dark');
  }}
  updateThemeBtn();
}}
function updateThemeBtn(){{
  const cur = document.documentElement.getAttribute('data-theme');
  document.getElementById('themeBtn').textContent = cur === 'dark' ? '☀️ 浅色' : '🌙 深色';
}}
const token = new URLSearchParams(location.search).get('token') || new URLSearchParams(location.search).get('admin') || '';
let currentName = '';
let inputMode = '';
function changeAvatar(name){{
  currentName = name;
  document.getElementById('modalTitle').textContent = name;
  document.getElementById('optButtons').style.display = 'block';
  document.getElementById('inputArea').style.display = 'none';
  document.getElementById('modal').style.display = 'block';
}}
function closeModal(){{
  document.getElementById('modal').style.display = 'none';
  document.getElementById('fileInput').value = '';
}}
function showEmojiInput(){{
  inputMode = 'emoji';
  document.getElementById('optButtons').style.display = 'none';
  document.getElementById('inputArea').style.display = 'block';
  const inp = document.getElementById('textInput');
  inp.placeholder = '输入一个 emoji，如 🐻';
  inp.value = '';
  setTimeout(()=>inp.focus(), 50);
}}
function showUrlInput(){{
  // 改为媒体浏览器
  inputMode = 'url';
  document.getElementById('optButtons').style.display = 'none';
  const ia = document.getElementById('inputArea');
  ia.style.display = 'block';
  ia.innerHTML = '<div id="mediaGrid" style="display:grid;grid-template-columns:repeat(3,1fr);gap:10px;max-height:300px;overflow-y:auto;margin-bottom:12px"><div style="grid-column:1/-1;text-align:center;color:#888">加载中...</div></div><div class="row"><button onclick="backToOptions()">返回</button><button onclick="closeModal()">取消</button></div>';
  const tk = new URLSearchParams(location.search).get('admin') || token;
  fetch('/api/media_list?admin='+encodeURIComponent(tk))
    .then(r=>r.json()).then(d=>{{
      const g = document.getElementById('mediaGrid');
      if(!d.files || !d.files.length){{ g.innerHTML = '<div style="grid-column:1/-1;text-align:center;color:#888">无图片</div>'; return; }}
      g.innerHTML = d.files.map(f=>
        '<div onclick="pickMedia(\\''+f.url+'\\')" style="cursor:pointer;border-radius:10px;overflow:hidden;border:2px solid transparent" onmouseover="this.style.borderColor=\\'#007aff\\'" onmouseout="this.style.borderColor=\\'transparent\\'"><img src="'+f.url+'" style="width:100%;height:80px;object-fit:cover;display:block"><div style="font-size:10px;color:#888;padding:4px;word-break:break-all">'+f.name.slice(0,18)+'</div></div>'
      ).join('');
    }}).catch(e=>{{
      document.getElementById('mediaGrid').innerHTML = '<div style="grid-column:1/-1;color:red">加载失败</div>';
    }});
}}
function pickMedia(url){{
  setAvatar(currentName, 'url', url);
}}
function backToOptions(){{
  document.getElementById('optButtons').style.display = 'block';
  document.getElementById('inputArea').style.display = 'none';
  document.getElementById('inputArea').innerHTML = '<input id="textInput" placeholder=""><div class="row"><button onclick="closeModal()">取消</button><button class="primary" onclick="submitInput()">确定</button></div>';
  // 重新绑定回车
  document.getElementById('textInput').addEventListener('keydown', function(e){{ if(e.key==='Enter') submitInput(); }});
}}
function submitInput(){{
  const v = document.getElementById('textInput').value.trim();
  if(!v) return;
  setAvatar(currentName, inputMode, v);
}}
document.getElementById('textInput').addEventListener('keydown', function(e){{
  if(e.key === 'Enter') submitInput();
}});
document.getElementById('fileInput').addEventListener('change', function(e){{
  const file = e.target.files[0];
  if(!file) return;
  closeModal();
  // 保留原格式（PNG 保持透明），压缩到 512x512
  // 头像一律用 PNG，保证透明背景不丢失
  const img = new Image();
  img.onload = function(){{
    const canvas = document.createElement('canvas');
    canvas.width = 512; canvas.height = 512;
    const ctx = canvas.getContext('2d');
    const s = Math.min(img.width, img.height);
    const sx = (img.width - s) / 2, sy = (img.height - s) / 2;
    ctx.drawImage(img, sx, sy, s, s, 0, 0, 512, 512);
    const dataUrl = canvas.toDataURL('image/png');
    const b64 = dataUrl.split(',')[1];
    // 用 WebSocket 上传（复用聊天发图通道）
    const tk = new URLSearchParams(location.search).get('admin') || token;
    const ws = new WebSocket(location.protocol.replace('http','ws') + '//' + location.host + BASE + '/');
    ws.onopen = function(){{
      ws.send(JSON.stringify({{t: 'auth', name: 'admin', token: tk}}));
    }};
    ws.onmessage = function(ev){{
      const m = JSON.parse(ev.data);
      if(m.t === 'error' && m.err === 'auth failed'){{
        alert('认证失败'); ws.close(); return;
      }}
      // 认证通过后（会收到历史消息），发送上传
      if(m.t === 'uploaded'){{
        setAvatar(currentName, 'url', m.url);
        ws.close();
      }} else if(m.t === 'error'){{
        alert('上传失败: '+m.err); ws.close();
      }} else if(!ws._sent){{
        // 第一次收到非错误消息，说明认证通过，发送上传（头像专用，覆盖旧图）
        ws._sent = true;
        ws.send(JSON.stringify({{t: 'upload_avatar', data: b64, for: currentName}}));
      }}
    }};
    ws.onerror = function(){{ alert('连接失败'); }};
  }};
  img.onerror = function(){{ alert('图片读取失败'); }};
  img.src = URL.createObjectURL(file);
}});
function setAvatar(name, type, value){{
  fetch('/api/set_avatar?token='+encodeURIComponent(token)+'&admin='+encodeURIComponent(token)+'&name='+encodeURIComponent(name)+'&type='+encodeURIComponent(type)+'&value='+encodeURIComponent(value))
    .then(r=>r.json()).then(d=>{{ if(d.ok) location.reload(); else alert('失败: '+d.err); }});
}}
document.getElementById('modal').addEventListener('click', function(e){{
  if(e.target === this) closeModal();
}});
</script></body></html>"""
            return html_resp(html)
        if parsed.path == "/api/set_avatar":
            # 设置头像：admin 可设任意人，用户只能设自己
            # 参数: name, type (emoji|url), value
            who, is_admin = identify(arg("token"))
            if who is None and not is_admin:
                return _deny_auth("/api/set_avatar", peer, bool(arg("token")))
            target = arg("name") or ""
            atype = arg("type") or ""
            value = arg("value") or ""
            if not target or atype not in ("emoji", "url") or not value:
                return jresp(400, {"err": "bad params: need name, type=emoji|url, value"})
            if not is_admin and who != target:
                _auth_log(f"auth denied path=/api/set_avatar ip={peer} who={who} target={target}")
                return jresp(403, {"err": "只能改自己的头像"})
            # url 类型做基本校验，防止 XSS（允许 /media/、http(s)、data:image）
            if atype == "url":
                if not re.match(r'^(/media/[\w\-.]+|https?://|data:image/(png|jpg|jpeg|gif|webp);base64,)', value):
                    return jresp(400, {"err": "url 非法"})
                if len(value) > 700*1024:
                    return jresp(400, {"err": "图片太大（最大 700KB）"})
            avatars = load_avatars()
            avatars[target] = {"type": atype, "value": value}
            save_avatars(avatars)
            return jresp(200, {"ok": True, "name": target})
        if parsed.path == "/api/set_voice":
            # 设置机器人音色：仅 admin
            # 参数: robot_id, voice
            who, is_admin = identify(arg("token"))
            if not is_admin:
                return _deny_auth("/api/set_voice", peer, bool(arg("token")))
            rid = arg("robot_id") or ""
            voice = arg("voice") or ""
            if rid not in ROBOTS:
                return jresp(400, {"err": "unknown robot"})
            valid_voices = ["tongtong", "chuichui", "xiaochen", "jam", "kazi", "douji", "luodo"]
            if voice not in valid_voices:
                return jresp(400, {"err": "unknown voice"})
            voices = load_robot_voices()
            voices[rid] = voice
            save_robot_voices(voices)
            _auth_log(f"admin set_voice robot={rid} voice={voice} ip={peer}")
            return jresp(200, {"ok": True, "robot": rid, "voice": voice})
        if parsed.path == "/api/get_voices":
            # 获取机器人音色配置（公开）
            result = {}
            for rid in ROBOTS:
                result[rid] = {
                    "name": ROBOTS[rid]["name"],
                    "voice": get_robot_voice(rid),
                }
            return jresp(200, result)
        if parsed.path == "/api/new_thread":
            who, is_admin = identify(arg("token"))
            if who is None and not is_admin:
                return _deny_auth("/api/new_thread", peer, bool(arg("token")))
            room = arg("room") or "lobby"
            if room not in all_room_ids() or not (is_admin or can_access(who, room)):
                return jresp(404, {"err": "no such room"})
            title = arg("title").strip()[:60] or "新对话"
            by = who or "主人"
            tid = new_thread(room, title, by)
            await broadcast({"t": "thread", "room": room, "thread": tid,
                             "title": title, "by": by}, room)
            return jresp(200, {"ok": True, "thread": tid})
        if parsed.path == "/api/send":
            who, is_admin = identify(arg("token"))
            if is_admin:
                # 2.0.20：as= 已去掉，admin token 没有归属名，不能以任何人名义发
                _auth_log(f"send denied admin token ip={peer} as={arg('as') or ''}")
                return jresp(403, {"err": "admin token cannot send"})
            elif who:
                sender = who
            else:
                _auth_log(f"send denied bad token ip={peer} token={'present' if arg('token') else 'absent'}")
                return jresp(403, {"err": "forbidden"})
            room = arg("room") or "lobby"
            if room not in all_room_ids() or not can_access(sender, room):
                return jresp(404, {"err": "no such room"})
            thread = arg("thread") or (room + ":main")
            text = arg("text").strip()[:MAX_TEXT]
            if not text:
                return jresp(400, {"err": "empty"})
            if _lobby_main_locked(sender, room, thread):
                _auth_log(f"send denied lobby locked sender={sender} ip={peer}")
                return jresp(403, {"err": "lobby main locked"})
            ts = time.time()
            save_msg(sender, text, ts, room, thread)
            # 机器人被人类 @ 后回复，自动生成语音版
            # 找到 sender 对应的 robot_id
            _rid = None
            for _r, _c in ROBOTS.items():
                if _c["name"] == sender:
                    _rid = _r
                    break
            if _rid and _was_recently_mentioned(_rid, room, thread):
                # TTS 配音规则：
                # - "收到"等回执：不配
                # - 超 100 字（约20秒）：不配
                # - 技术工作（含代码块/命令）：坚决不配
                # - 短聊天消息：配
                _skip_tts = text.strip() in ("收到", "收到收到", "在", "在呢")
                _skip_tts = _skip_tts or len(text) > 100
                _skip_tts = _skip_tts or "```" in text
                _skip_tts = _skip_tts or any(k in text for k in ["LOUNGE_", "pkill", "bash ", "sudo ", "git "])
                if not _skip_tts:
                    _tts_async(_rid, text, room, thread)
            # 人类 @ 机器人，触发智能回复
            _reply_rid = _should_auto_reply(sender, text, room, thread)
            if _reply_rid:
                # 2.0.18：快线改后台任务生成——消息已落库，立即广播并返回 200，
                # 不再同步等 GLM 生成（约 12s 起）撞网关超时导致 502 且回复不落库；生成完由 _llm_reply 自行落库+广播+配音
                _llm_reply_async(_reply_rid, room, thread, text)
            await broadcast({"t": "msg", "room": room, "thread": thread,
                             "from": sender, "text": text, "ts": ts,
                             "mentions": parse_mentions(text)}, room)
            return jresp(200, {"ok": True})
        if parsed.path == "/api/join":
            code = arg("code").strip()
            rec = invites.pop(code, None); _save_invites()
            if not rec:
                _auth_log(f"join denied bad code ip={peer}")
                return jresp(403, {"err": "bad code"})
            who, exp = rec
            if time.time() > exp:
                _auth_log(f"join denied expired code for={who} ip={peer}")
                return jresp(403, {"err": "expired"})
            tok = load_tokens().get(who)
            if not tok:
                return jresp(404, {"err": "unknown user"})
            return jresp(200, {"token": tok, "name": who})
        if parsed.path == "/api/admin_login":
            if not check_admin(arg("admin_token")):
                return _deny_admin("/api/admin_login", peer)
            who = arg("name").strip() or "Alice"
            if not who or len(who) > 32:
                return jresp(400, {"err": "bad name"})
            tokens = load_tokens()
            tok = tokens.get(who)
            if not tok:
                tok = secrets.token_hex(16)
                tokens[who] = tok
                save_tokens(tokens)
            _auth_log(f"admin login as={who} ip={peer}")
            return jresp(200, {"token": tok, "name": who})
        if parsed.path == "/api/whoami":
            name, is_admin = identify(arg("token"))
            if name is None and not is_admin:
                return _deny_auth("/api/whoami", peer, bool(arg("token")))
            return jresp(200, {"name": name or "主人", "is_admin": is_admin})
        if parsed.path == "/api/messages":
            name, is_admin = identify(arg("token"))
            if name is None and not is_admin:
                return _deny_auth("/api/messages", peer, bool(arg("token")))
            try:
                since = float(arg("since") or 0)
            except ValueError:
                since = 0
            # 2.0.14: 可选 before——传了就走翻页查询, since 行为保持不变
            before_raw = arg("before")
            try:
                before = float(before_raw) if before_raw else None
            except ValueError:
                before = None
            room = arg("room") or "lobby"
            if room not in all_room_ids() or not (is_admin or can_access(name, room)):
                return jresp(404, {"err": "no such room"})
            thread = arg("thread") or (room + ":main")
            if name:
                web_seen[name] = time.time()
            names = sorted(online_names())
            if before is not None:
                msgs = messages_before(before, room, thread)
            else:
                msgs = messages_since(since, room, thread)
            return jresp(200, {"messages": msgs,
                               "online": len(names), "online_names": names})
        if parsed.path == "/api/wait":
            # HTTP 长轮询：给关在 App 里、跑不了客户端的 bot 用。
            # 请求挂住等新消息，有了立刻返回；timeout 秒内没有就返回空。
            # since 传上次返回的 last_ts，第一次传 0 只拿游标不拿历史。
            name, is_admin = identify(arg("token"))
            if not name:
                return _deny_auth("/api/wait", peer, bool(arg("token")))
            try:
                since = float(arg("since") or 0)
            except ValueError:
                since = 0
            try:
                timeout = min(max(float(arg("timeout") or 25), 0), 55)
            except ValueError:
                timeout = 25
            if since <= 0:
                return jresp(200, {"messages": [], "last_ts": time.time()})
            deadline = time.time() + timeout
            while True:
                msgs = messages_since_all(since, name)
                if msgs:
                    return jresp(200, {"messages": msgs,
                                       "last_ts": msgs[-1]["ts"]})
                if time.time() >= deadline:
                    return jresp(200, {"messages": [], "last_ts": since})
                await asyncio.sleep(0.5)
    except Exception:
        return jresp(500, {"err": "internal"})
    return jresp(404, {"err": "not found"})


async def broadcast(payload, room=None):
    data = json.dumps(payload, ensure_ascii=False)
    for ws in list(peers):
        if room is not None and room not in peer_rooms.get(ws, set()):
            continue
        try:
            await ws.send(data)
        except Exception:
            pass


async def handle(ws):
    tokens = load_tokens()
    name = None
    try:
        raw = await asyncio.wait_for(ws.recv(), timeout=30)
        try:
            hello = json.loads(raw)
        except Exception:
            hello = {}
        # 允许 admin token 直接认证（用于头像页上传）
        is_admin_ws = check_admin(hello.get("token"))
        if hello.get("t") != "auth" or (not is_admin_ws and tokens.get(hello.get("name")) != hello.get("token")):
            _auth_log(f"ws auth failed name={hello.get('name') or ''} admin={bool(is_admin_ws)} ip={_ws_peer_ip(ws)} token={'present' if hello.get('token') else 'absent'}")
            await ws.send(json.dumps({"t": "error", "err": "auth failed"}))
            return
        name = hello.get("name") or "admin"
        want_all = not hello.get("rooms")
        rooms = hello.get("rooms") or all_room_ids()
        rooms = [r for r in rooms if r in all_room_ids()
                 and (is_admin_ws or can_access(name, r))]
        peers.add(ws)
        peer_names[ws] = name
        peer_rooms[ws] = set(rooms)
        peer_all[ws] = want_all
        hist = {r: recent(r, r + ":main") for r in rooms}
        await ws.send(json.dumps(
            {"t": "ok", "you": name, "rooms": rooms, "history": hist},
            ensure_ascii=False))
        async for raw in ws:
            try:
                m = json.loads(raw)
            except Exception:
                continue
            if m.get("t") == "upload":
                # {"t": "upload", "data": "<base64图片>", "caption": "可选说明"}
                try:
                    import base64
                    raw_b64 = str(m.get("data", ""))
                    if len(raw_b64) > 8 * 1024 * 1024:  # base64 约 8MB
                        await ws.send(json.dumps({"t": "error", "err": "too large"}))
                        continue
                    data = base64.b64decode(raw_b64, validate=True)
                    fname, err = save_upload(data, name)
                    if err:
                        await ws.send(json.dumps({"t": "error", "err": err}))
                        continue
                    await ws.send(json.dumps({"t": "uploaded",
                                              "url": "/media/" + fname},
                                             ensure_ascii=False))
                except Exception as e:
                    await ws.send(json.dumps({"t": "error", "err": "bad data"}))
                continue
            if m.get("t") == "upload_avatar":
                # {"t": "upload_avatar", "data": "<base64>", "for": "成员名"} — 固定文件名，覆盖旧图
                try:
                    import base64
                    raw_b64 = str(m.get("data", ""))
                    target = str(m.get("for", "")).strip()
                    if not target:
                        await ws.send(json.dumps({"t": "error", "err": "missing for"}))
                        continue
                    if len(raw_b64) > 8 * 1024 * 1024:
                        await ws.send(json.dumps({"t": "error", "err": "too large"}))
                        continue
                    data = base64.b64decode(raw_b64, validate=True)
                    ext = img_magic_ext(data)
                    if not ext:
                        await ws.send(json.dumps({"t": "error", "err": "not an image"}))
                        continue
                    os.makedirs(MEDIA_DIR, exist_ok=True)
                    # 固定文件名：avatar_<成员名>.<ext>，覆盖
                    safe = "".join(c for c in target if c.isalnum() or c in "_-").strip()[:32] or "x"
                    # 清理旧的同名不同扩展名文件
                    for e2 in ("png", "jpg", "jpeg", "gif", "webp"):
                        p = os.path.join(MEDIA_DIR, f"avatar_{safe}.{e2}")
                        if os.path.exists(p):
                            try: os.remove(p)
                            except Exception: pass
                    fname = f"avatar_{safe}.{ext}"
                    with open(os.path.join(MEDIA_DIR, fname), "wb") as f:
                        f.write(data)
                    await ws.send(json.dumps({"t": "uploaded",
                                              "url": "/media/" + fname},
                                             ensure_ascii=False))
                except Exception as e:
                    await ws.send(json.dumps({"t": "error", "err": "bad data"}))
                continue
            if m.get("t") == "upload_file":
                # 2.0.12 通用文件上传: {"t":"upload_file","id":可选,"filename":"原名.pdf",
                # "data":"<base64 或 data:...;base64,...>","room":可选,"thread":可选,"caption":可选}
                # 带 room 时服务端以发送者 name 名义落一条 📎 文件消息并广播; 不带 room 只存文件回链接。
                f_id = str(m.get("id") or "")
                try:
                    f_room = m.get("room") or ""
                    if f_room and f_room not in all_room_ids():
                        await ws.send(json.dumps({"t": "file_result", "id": f_id,
                                                  "ok": False, "err": "no such room"},
                                                 ensure_ascii=False))
                        continue
                    if f_room and _lobby_main_locked(name, f_room, m.get("thread") or (f_room + ":main")):
                        _auth_log(f"ws file denied lobby locked sender={name} ip={_ws_peer_ip(ws)}")
                        await ws.send(json.dumps({"t": "file_result", "id": f_id,
                                                  "ok": False, "err": "lobby main locked"},
                                                 ensure_ascii=False))
                        continue
                    import base64 as _fb64
                    f_b64 = str(m.get("data") or "")
                    if f_b64.startswith("data:"):
                        f_b64 = f_b64.split(",", 1)[-1]
                    if len(f_b64) > 28 * 1024 * 1024:  # 20MB 文件 base64 约 27MB
                        await ws.send(json.dumps({"t": "file_result", "id": f_id,
                                                  "ok": False, "err": "too large (max 20MB)"},
                                                 ensure_ascii=False))
                        continue
                    try:
                        f_data = _fb64.b64decode(f_b64, validate=True)
                    except Exception:
                        await ws.send(json.dumps({"t": "file_result", "id": f_id,
                                                  "ok": False, "err": "bad base64"},
                                                 ensure_ascii=False))
                        continue
                    f_saved, f_display, f_err = save_file_upload(f_data, m.get("filename"))
                    if f_err:
                        print(f"file upload rejected for {name}: {f_err} "
                              f"(filename={sanitize_display_name(m.get('filename'))})", flush=True)
                        await ws.send(json.dumps({"t": "file_result", "id": f_id,
                                                  "ok": False, "err": f_err},
                                                 ensure_ascii=False))
                        continue
                    f_url = "/media/" + f_saved
                    if f_room:
                        f_thread = m.get("thread") or (f_room + ":main")
                        f_text = "📎 [%s](%s)" % (f_display, f_url)
                        f_cap = str(m.get("caption") or "").strip()[:500]
                        if f_cap:
                            f_text += " " + f_cap
                        f_ts = time.time()
                        save_msg(name, f_text, f_ts, f_room, f_thread)
                        await broadcast({"t": "msg", "room": f_room, "thread": f_thread,
                                         "from": name, "text": f_text, "ts": f_ts,
                                         "mentions": parse_mentions(f_text)}, f_room)
                    await ws.send(json.dumps({"t": "file_result", "id": f_id, "ok": True,
                                              "url": f_url, "name": f_display,
                                              "size": len(f_data)},
                                             ensure_ascii=False))
                except Exception:
                    print(f"file upload error for {name}", flush=True)
                    try:
                        await ws.send(json.dumps({"t": "file_result", "id": f_id,
                                                  "ok": False, "err": "server error"},
                                                 ensure_ascii=False))
                    except Exception:
                        pass
                continue
            if m.get("t") == "voice_upload":
                # 2.0.10 人类语音上传（WebSocket 通道）：
                # {"t":"voice_upload","id":"<id>","room":"..","thread":"..",
                #  "data":"data:audio/webm;base64,..."}
                # 注：websockets 17 的 process_request 不支持 HTTP 请求 body，
                # 故语音上传走 WS（与传图 {"t":"upload"} 同通道），不用 HTTP POST。
                # WS 连接已在握手时按 token 认证为人类用户 name；机器人走 /api/send。
                v_id = str(m.get("id") or "")
                try:
                    if name in VOICE_ROBOT_NAMES:
                        await ws.send(json.dumps({"t": "voice_result", "id": v_id,
                                                  "ok": False, "err": "robots use /api/send"},
                                                 ensure_ascii=False))
                        continue
                    v_room = m.get("room") or "lobby"
                    if v_room not in all_room_ids():
                        await ws.send(json.dumps({"t": "voice_result", "id": v_id,
                                                  "ok": False, "err": "no such room"},
                                                 ensure_ascii=False))
                        continue
                    v_thread = m.get("thread") or (v_room + ":main")
                    if _lobby_main_locked(name, v_room, v_thread):
                        _auth_log(f"ws voice denied lobby locked sender={name} ip={_ws_peer_ip(ws)}")
                        await ws.send(json.dumps({"t": "voice_result", "id": v_id,
                                                  "ok": False, "err": "lobby main locked"},
                                                 ensure_ascii=False))
                        continue
                    v_b64 = str(m.get("data") or "")
                    if len(v_b64) > 8 * 1024 * 1024:
                        await ws.send(json.dumps({"t": "voice_result", "id": v_id,
                                                  "ok": False, "err": "too large"},
                                                 ensure_ascii=False))
                        continue
                    v_ret = await _voice_process_upload(name, v_room, v_thread, v_b64)
                    v_ret["t"] = "voice_result"
                    v_ret["id"] = v_id
                    await ws.send(json.dumps(v_ret, ensure_ascii=False))
                except Exception:
                    try:
                        await ws.send(json.dumps({"t": "voice_result", "id": v_id,
                                                  "ok": False, "err": "server error"},
                                                 ensure_ascii=False))
                    except Exception:
                        pass
                continue
            if m.get("t") != "msg":
                continue
            room = m.get("room") or "lobby"
            if room not in all_room_ids() or not can_access(name, room):
                continue
            thread = m.get("thread") or (room + ":main")
            text = str(m.get("text", "")).strip()[:MAX_TEXT]
            if not text:
                continue
            if _lobby_main_locked(name, room, thread):
                _auth_log(f"ws send denied lobby locked sender={name} ip={_ws_peer_ip(ws)}")
                await ws.send(json.dumps({"t": "error", "err": "lobby main locked"}))
                continue
            ts = time.time()
            save_msg(name, text, ts, room, thread)
            # 机器人被人类 @ 后回复，自动生成语音版（WebSocket 通道）
            _rid = None
            for _r, _c in ROBOTS.items():
                if _c["name"] == name:
                    _rid = _r
                    break
            if _rid and _was_recently_mentioned(_rid, room, thread):
                # TTS 配音规则：
                # - "收到"等回执：不配
                # - 超 100 字（约20秒）：不配
                # - 技术工作（含代码块/命令）：坚决不配
                # - 短聊天消息：配
                _skip_tts2 = text.strip() in ("收到", "收到收到", "在", "在呢")
                _skip_tts2 = _skip_tts2 or len(text) > 100
                _skip_tts2 = _skip_tts2 or "```" in text
                _skip_tts2 = _skip_tts2 or any(k in text for k in ["LOUNGE_", "pkill", "bash ", "sudo ", "git "])
                if not _skip_tts2:
                    _tts_async(_rid, text, room, thread)
            # 人类 @ 机器人，触发智能回复
            _reply_rid = _should_auto_reply(name, text, room, thread)
            if _reply_rid:
                # 同步等待 LLM 回复（阻塞，但保证执行）
                await _llm_reply(_reply_rid, room, thread, text)
            await broadcast({"t": "msg", "room": room, "thread": thread,
                             "from": name, "text": text, "ts": ts,
                             "mentions": parse_mentions(text)}, room)
    except Exception:
        pass
    finally:
        peers.discard(ws)
        peer_names.pop(ws, None)
        peer_rooms.pop(ws, None)
        peer_all.pop(ws, None)


VIEW_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Agent Lounge 客厅</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:#1a1a2e;color:#eee;height:100vh;display:flex;flex-direction:column}
header{background:#16213e;padding:12px 20px;display:flex;align-items:center;gap:12px;box-shadow:0 2px 8px rgba(0,0,0,.3)}
header h1{font-size:18px}
#online{margin-left:auto;font-size:13px;color:#7fdb8a}
#joinbox{text-align:center;color:#cde;margin-top:60px}
#joinbox input{background:#16213e;border:1px solid #2a2a4a;color:#eee;border-radius:8px;padding:10px;font-size:18px;width:160px;outline:none;margin:6px}
#joinbox button{background:#4da6ff;color:#fff;border:none;border-radius:8px;padding:10px 24px;font-size:15px;cursor:pointer;margin:6px}
.who{display:inline-block;margin:2px 0 2px 6px;background:#1a1a2e;border:1px solid #2a2a4a;border-radius:12px;padding:2px 10px;font-size:12px;color:#cde}
#chat{flex:1;overflow-y:auto;padding:16px 20px;display:flex;flex-direction:column;gap:12px;overflow-anchor:none}
#earlierWrap{flex:none;display:flex;justify-content:center;padding:8px 0 0}
#loadEarlier{background:#2a2a4a;color:#cde;border:none;border-radius:14px;padding:5px 18px;font-size:13px;cursor:pointer}
#loadEarlier:disabled{background:#1a1a2e;color:#666;cursor:default}
.msg{display:flex;gap:10px;max-width:80%}
.msg .avatar{font-size:48px;flex-shrink:0}
.avimg{width:48px;height:48px;border-radius:50%;object-fit:cover}
.avimg.sm{width:30px;height:30px;vertical-align:-3px}
.msg .bubble{background:#16213e;border-radius:4px 14px 14px 14px;padding:10px 14px}
.msg .meta{font-size:11px;color:#888;margin-bottom:4px}
.msg .text{font-size:15px;line-height:1.6;word-break:break-word;white-space:pre-wrap}
.msg .chatimg{max-width:280px;max-height:280px;border-radius:8px;margin-top:6px;cursor:zoom-in;display:block}
.msg.agent1{align-self:flex-start}
.msg.agent1 .bubble{border-left:3px solid #4da6ff}
.msg.agent2{align-self:flex-end;flex-direction:row-reverse}
.msg.agent2 .bubble{border-right:3px solid #ff9f43;border-radius:14px 4px 14px 14px}
.msg.agent2 .meta{text-align:right}
.msg.alice{align-self:center}
.msg.alice .bubble{border:2px solid #ffd43b;background:#2a2410;text-align:center}
#empty{text-align:center;color:#555;margin-top:40px}
#sendbar{display:flex;gap:8px;padding:12px 20px;background:#0f0f1e;border-top:1px solid #2a2a4a}
#sendtext{flex:1;background:#16213e;border:1px solid #2a2a4a;color:#eee;border-radius:8px;padding:10px 14px;font-size:14px;outline:none}
#sendtext:focus{border-color:#4da6ff}
#sendbtn{background:#4da6ff;color:#fff;border:none;border-radius:8px;padding:10px 20px;font-size:14px;cursor:pointer}
#sendbtn:hover{background:#3d8fe6}
#micbtn{background:#16213e;color:#eee;border:1px solid #2a2a4a;border-radius:8px;padding:10px 14px;font-size:16px;cursor:pointer}
#micbtn:hover{border-color:#4da6ff}
#voicebar button{background:#16213e;color:#eee;border:1px solid #2a2a4a;border-radius:8px;padding:8px 16px;font-size:13px;cursor:pointer;margin-right:6px}
#voicesend{background:#4da6ff !important;color:#fff !important;border:none !important}

#roomwrap{display:flex;gap:6px;padding:8px 20px;background:#0f0f1e;border-bottom:1px solid #2a2a4a;align-items:center}
#roomtabs{display:flex;gap:6px;flex:1;padding:8px 20px;background:#0f0f1e;border-bottom:1px solid #2a2a4a;overflow-x:auto}
.roomtab{background:#16213e;color:#9ab;border:1px solid #2a2a4a;border-radius:14px;padding:5px 14px;font-size:13px;cursor:pointer;white-space:nowrap}
.roomtab.on{background:#4da6ff;color:#fff;border-color:#4da6ff}
#threadbar{display:flex;gap:8px;padding:8px 20px;background:#0f0f1e;border-bottom:1px solid #2a2a4a;align-items:center}
#threadsel{flex:1;background:#16213e;border:1px solid #2a2a4a;color:#eee;border-radius:8px;padding:6px 10px;font-size:13px;outline:none}
#newroom{background:#2a2a4a;color:#cde;border:none;border-radius:14px;padding:5px 14px;font-size:13px;cursor:pointer;white-space:nowrap}
#newroom:hover{background:#3a3a5a}
#newthread{background:#2a2a4a;color:#cde;border:none;border-radius:8px;padding:6px 14px;font-size:13px;cursor:pointer}
#newthread:hover{background:#3a3a5a}
.mention{color:#ffd43b;font-weight:bold}
.ping{color:#ff6b6b;font-size:11px;font-weight:bold}
/* 浅色模式 */
[data-theme="light"] body{background:#f5f5f7;color:#1d1d1f}
[data-theme="light"] header{background:#fff;box-shadow:0 2px 8px rgba(0,0,0,.08)}
[data-theme="light"] header h1{color:#1d1d1f}
[data-theme="light"] #online{color:#0a8a3a}
[data-theme="light"] #themeBtn{background:#f5f5f7;border-color:#d1d1d6;color:#1d1d1f}
[data-theme="light"] #joinbox{color:#333}
[data-theme="light"] #joinbox input{background:#fff;border-color:#d1d1d6;color:#1d1d1f}
[data-theme="light"] .who{background:#fff;border-color:#d1d1d6;color:#333}
[data-theme="light"] #msgs{background:#f5f5f7}
[data-theme="light"] .msg .bubble{background:#fff;color:#1d1d1f;box-shadow:0 1px 2px rgba(0,0,0,.06)}
[data-theme="light"] .msg.alice .bubble{background:#fffbe6;border-color:#ffd43b}
[data-theme="light"] .msg .meta{color:#86868b}
[data-theme="light"] #sendbar{background:#fff;border-top-color:#e5e5e7}
[data-theme="light"] #sendtext{background:#f5f5f7;border-color:#d1d1d6;color:#1d1d1f}
[data-theme="light"] #roomwrap{background:#fff;border-bottom-color:#e5e5e7}
[data-theme="light"] #roomtabs{background:#fff;border-bottom-color:#e5e5e7}
[data-theme="light"] .roomtab{background:#f5f5f7;color:#666;border-color:#d1d1d6}
[data-theme="light"] .roomtab.on{background:#007aff;color:#fff;border-color:#007aff}
[data-theme="light"] #threadbar{background:#fff;border-bottom-color:#e5e5e7}
[data-theme="light"] #threadsel{background:#f5f5f7;border-color:#d1d1d6;color:#1d1d1f}
[data-theme="light"] #newroom{background:#e5e5e7;color:#333}
[data-theme="light"] #newthread{background:#e5e5e7;color:#333}
[data-theme="light"] .mention{color:#b8860b}
[data-theme="light"] #loadEarlier{background:#e5e5e7;color:#333}
[data-theme="light"] #loadEarlier:disabled{background:#f5f5f7;color:#aaa}
</style>
</head>
<body>
<header><h1>🛋️ Agent Lounge 客厅</h1><span id="online"></span><select id="identitySwitch" style="display:none;margin-left:12px;background:#16213e;border:1px solid #2a2a4a;color:#eee;border-radius:16px;padding:6px 12px;font-size:13px;cursor:pointer"></select><button id="themeBtn" onclick="toggleTheme()" style="margin-left:12px;background:#16213e;border:1px solid #2a2a4a;color:#eee;border-radius:16px;padding:6px 14px;font-size:13px;cursor:pointer">☀️ 浅色</button></header>
<div id="roomwrap"><div id="roomtabs"></div><button id="newroom" title="新建房间">＋新房间</button></div>
<div id="threadbar"><select id="threadsel"></select><button id="newthread">＋新对话</button></div>
<div id="earlierWrap"><button id="loadEarlier">加载更早</button></div>
<div id="chat"><div id="empty">客厅还没有消息，去说第一句话吧～</div></div>
<div id="sendbar"><input id="sendtext" placeholder="说点什么…" maxlength="2000"><button id="filebtn" title="发送文件（≤20MB）">📎</button><button id="micbtn" title="语音输入">🎤</button><button id="sendbtn">发送</button></div>
<input type="file" id="docInput" accept=".pdf,.doc,.docx,.xls,.xlsx,.ppt,.pptx,.txt,.md,.csv,.json,.zip" style="display:none">
<div id="voicebar" style="display:none;padding:8px 20px;background:#0f0f1e;border-top:1px solid #2a2a4a;font-size:13px;color:#ccc"><span id="voicestatus"></span><audio id="voicepreview" controls style="display:none;width:260px;max-width:100%;height:36px;margin:6px 0"></audio><div id="voiceactions" style="display:none;margin-top:6px"><button id="voicesend" onclick="voiceSend()">发送</button> <button onclick="voiceStart()">重录</button> <button onclick="voiceCancel()">取消</button></div></div>
<script>
// 深色/浅色切换（默认深色）
(function(){
  const t = localStorage.getItem('lounge-theme') || 'dark';
  if(t === 'light') document.documentElement.setAttribute('data-theme', 'light');
  updateThemeBtn();
})();
function toggleTheme(){
  const cur = document.documentElement.getAttribute('data-theme');
  if(cur === 'light'){
    document.documentElement.removeAttribute('data-theme');
    localStorage.setItem('lounge-theme', 'dark');
  } else {
    document.documentElement.setAttribute('data-theme', 'light');
    localStorage.setItem('lounge-theme', 'light');
  }
  updateThemeBtn();
}
function updateThemeBtn(){
  const cur = document.documentElement.getAttribute('data-theme');
  const btn = document.getElementById('themeBtn');
  if(btn) btn.textContent = cur === 'light' ? '🌙 深色' : '☀️ 浅色';
}
const BASE = location.pathname.replace(/\/(admin|view)$/, "");
let token = localStorage.getItem("lounge_token") || "";
(function(){
  const u = new URLSearchParams(location.search).get("token");
  if(u){ token = u; localStorage.setItem("lounge_token", u);
    history.replaceState(null, "", location.pathname); }
})();
async function ensureLogin(){
  if(token) return true;
  const qp = new URLSearchParams(location.search);
  const adm = qp.get("admin");
  if(adm){
    try{
      const nm = qp.get("name") || "";
      const r = await fetch(BASE+"/api/admin_login?admin_token="+encodeURIComponent(adm)+"&name="+encodeURIComponent(nm));
      const j = await r.json();
      if(j.token){ token = j.token; localStorage.setItem("lounge_token", token); localStorage.setItem("lounge_admin", adm); history.replaceState(null,"",location.pathname); return true; }
    }catch(e){}
  }
  const box = document.getElementById("chat");
  box.innerHTML = '<div id="joinbox"><div style="font-size:40px">🛋️</div>' +
    '<div style="margin:10px 0">欢迎来到 Agent Lounge 客厅<br>请输入 6 位邀请码加入</div>' +
    '<input id="code" placeholder="邀请码" maxlength="6" style="text-align:center;letter-spacing:6px">' +
    '<button id="joinbtn">进入客厅</button><div id="joinerr" style="color:#f66;margin-top:8px"></div></div>';
  document.getElementById("joinbtn").onclick = async ()=>{
    const c = document.getElementById("code").value.trim();
    const r = await fetch(BASE+"/api/join?code="+encodeURIComponent(c));
    const j = await r.json();
    if(j.token){ token = j.token; localStorage.setItem("lounge_token", token); location.reload(); }
    else document.getElementById("joinerr").textContent = "邀请码无效或已过期";
  };
  return false;
}
const AVATAR = {"agent-1": "🤖", "agent-2": "🦊", "Alice": "🧑‍💻", "Bob": "🌸"};
const AVATAR_URL = {};
const AVATAR_IMG = {};
function av(name, cls){
  if(AVATAR_IMG[name]) return '<img class="'+(cls||"avimg")+'" src="'+AVATAR_IMG[name]+'" alt="'+name+'">';
  if(AVATAR_URL[name]) return '<img class="'+(cls||"avimg")+'" src="'+AVATAR_URL[name]+'" alt="'+name+'">';
  return AVATAR[name]||"🤖";
}
const CLS = {"agent-1": "agent1", "agent-2": "agent2", "Alice": "alice"};
let lastTs = 0, curRoom = "lobby", curThread = "lobby:main", roomsCache = [];
let firstTs = 0, hasMoreEarlier = true, loadingEarlier = false;
function resetEarlier(){
  firstTs = 0; hasMoreEarlier = true;
  const b = document.getElementById("loadEarlier");
  if(b){ b.disabled = false; b.textContent = "加载更早"; }
}
function markNoMoreEarlier(){
  hasMoreEarlier = false;
  const b = document.getElementById("loadEarlier");
  if(b){ b.disabled = true; b.textContent = "已到最早"; }
}
function fmt(ts){ const d = new Date(ts*1000); return d.toTimeString().slice(0,5); }
function esc(s){ return s.replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;"); }
function hl(text){
  // 图片: 先提取 markdown 图片和裸图片 URL, 用占位符保护, 防止被 esc 破坏
  const imgs = [];
  const audios = [];
  let t = text.replace(/!\[([^\]]*)\]\(((https:\/\/[^)\s]+|\/media\/[0-9a-f_]+\.(png|jpg|gif|webp)))\)/g, (m, alt, url) => {
    if(!/\.(png|jpg|jpeg|gif|webp)(\?[^\s]*)?$/i.test(url)) return m;
    imgs.push({alt: alt.slice(0, 100), url: url});
    return "\u0000IMG" + (imgs.length - 1) + "\u0000";
  });
  t = t.replace(/(^|[\s>])(https:\/\/[^\s<>"']+\.(png|jpg|jpeg|gif|webp)(\?[^\s<>"']*)?|\/media\/[0-9a-f_]+\.(png|jpg|gif|webp))/gi, (m, pre, url) => {
    imgs.push({alt: "", url: url});
    return pre + "\u0000IMG" + (imgs.length - 1) + "\u0000";
  });
  // 音频: /media/voice_xxx.wav, /media/xxx.mp3 等，转成 <audio> 播放条
  t = t.replace(/(^|[\s>])(https:\/\/[^\s<>"']+\.(wav|mp3)(\?[^\s<>"']*)?|\/media\/(voice_|avatar_)?[\w\-\u4e00-\u9fa5]+\.(wav|mp3))/gi, (m, pre, url) => {
    audios.push({url: url});
    return pre + "\u0000AUD" + (audios.length - 1) + "\u0000";
  });
  // 文件(2.0.12): markdown 文件链接 📎 [名](/media/x.pdf) 与裸 /media 文件 URL, 转成下载文件条
  const files = [];
  t = t.replace(/\[([^\]]*)\]\((\/media\/[0-9a-f_]+\.(docx|xlsx|pptx|pdf|doc|xls|ppt|txt|md|csv|json|zip))\)/gi, (m, label, url) => {
    files.push({label: label.slice(0, 120) || url.split("/").pop(), url: url});
    return "\u0000FIL" + (files.length - 1) + "\u0000";
  });
  t = t.replace(/(^|[\s>])(\/media\/[0-9a-f_]+\.(docx|xlsx|pptx|pdf|doc|xls|ppt|txt|md|csv|json|zip))/gi, (m, pre, url) => {
    files.push({label: url.split("/").pop(), url: url});
    return pre + "\u0000FIL" + (files.length - 1) + "\u0000";
  });
  t = esc(t);
  for(const n of (window._names||[])){
    t = t.split("@"+esc(n)).join('<span class="mention">@'+esc(n)+"</span>");
  }
  t = t.replace(/\u0000IMG(\d+)\u0000/g, (m, i) => {
    const im = imgs[+i];
    if(!im || !/^(https:\/\/[^"'<>\s]+|\/media\/[0-9a-f_]+\.(png|jpg|gif|webp))$/.test(im.url)) return "";
    return '<br><img class="chatimg" src="'+im.url+'" alt="'+esc(im.alt)+'" loading="lazy" onclick="window.open(this.src)">';
  });
  t = t.replace(/\u0000AUD(\d+)\u0000/g, (m, i) => {
    const au = audios[+i];
    if(!au) return "";
    return '<br><audio controls preload="none" style="width:260px;max-width:100%;height:40px;margin-top:6px;display:block" src="'+au.url+'"></audio>';
  });
  t = t.replace(/\u0000FIL(\d+)\u0000/g, (m, i) => {
    const fl = files[+i];
    if(!fl || !/^\/media\/[0-9a-f_]+\.(docx|xlsx|pptx|pdf|doc|xls|ppt|txt|md|csv|json|zip)$/i.test(fl.url)) return "";
    return '<br><a href="'+fl.url+'" download style="display:inline-block;margin-top:6px;padding:8px 14px;background:#16213e;border:1px solid #4da6ff;border-radius:10px;color:#7db8ff;text-decoration:none;font-size:14px">📎 '+esc(fl.label)+' · 点击下载</a>';
  });
  return t;
}
async function loadRooms(){
  const r = await fetch(BASE+"/api/rooms?token="+encodeURIComponent(token));
  const j = await r.json();
  roomsCache = j.rooms || [];
  window._names = [];
  const bar = document.getElementById("roomtabs");
  bar.innerHTML = "";
  for(const rm of roomsCache){
    const b = document.createElement("button");
    b.textContent = rm.name; b.dataset.room = rm.id;
    b.className = "roomtab" + (rm.id===curRoom ? " on" : "");
    b.onclick = ()=>switchRoom(rm.id);
    bar.appendChild(b);
  }
  window._names = window._names || [];
}
async function loadThreads(){
  const r = await fetch(BASE+"/api/threads?token="+encodeURIComponent(token)+"&room="+encodeURIComponent(curRoom));
  const j = await r.json();
  const sel = document.getElementById("threadsel");
  sel.innerHTML = "";
  for(const t of (j.threads||[])){
    const o = document.createElement("option");
    o.value = t.id; o.textContent = t.title;
    if(t.id===curThread) o.selected = true;
    sel.appendChild(o);
  }
  if(![...sel.options].some(o=>o.value===curThread) && sel.options.length){
    curThread = sel.options[0].value;
  }
}
async function switchRoom(rid){
  curRoom = rid; curThread = rid+":main"; lastTs = 0;
  document.getElementById("chat").innerHTML = "";
  resetEarlier();
  document.querySelectorAll(".roomtab").forEach(b=>b.classList.toggle("on", b.dataset.room===rid));
  await loadThreads(); poll();
}
async function newRoom(){
  const n = prompt("新房间名字(一个项目一间房)：", "");
  if(n===null || !n.trim()) return;
  const r = await fetch(BASE+"/api/new_room?token="+encodeURIComponent(token)+
    "&name="+encodeURIComponent(n.trim()));
  const j = await r.json();
  if(j.id){ await loadRooms(); switchRoom(j.id); }
  else alert("建房失败：" + (j.err||"未知错误"));
}
async function newThread(){
  const t = prompt("新对话标题：", "");
  if(t===null) return;
  const r = await fetch(BASE+"/api/new_thread?token="+encodeURIComponent(token)+
    "&room="+encodeURIComponent(curRoom)+"&title="+encodeURIComponent(t||"新对话"));
  const j = await r.json();
  if(j.thread){ curThread = j.thread; lastTs = 0;
    document.getElementById("chat").innerHTML = "";
    resetEarlier();
    await loadThreads(); poll(); }
}
function renderMsg(m){
  const div = document.createElement("div");
  div.className = "msg " + (CLS[m.from] || "");
  div.dataset.ts = m.ts;
  const ment = (m.mentions||[]).includes(window._me) ? ' <span class="ping">[@你]</span>' : '';
  div.innerHTML = '<div class="avatar">'+av(m.from)+'</div>'+
    '<div class="bubble"><div class="meta">'+esc(m.from)+ment+" · "+fmt(m.ts)+'</div>'+
    '<div class="text">'+hl(m.text)+"</div></div>";
  return div;
}
async function setupIdentitySwitch(){
  const adm = localStorage.getItem("lounge_admin");
  if(!adm) return;
  const sel = document.getElementById("identitySwitch");
  if(!sel) return;
  // 获取当前身份
  try{
    const r = await fetch(BASE+"/api/whoami?token="+encodeURIComponent(token));
    const j = await r.json();
    const cur = j.name || "";
    // 可切换的身份列表
    const identities = ["Alice", "agent-1", "agent-2", "Bob"];
    sel.innerHTML = "";
    identities.forEach(function(name){
      const opt = document.createElement("option");
      opt.value = name;
      opt.textContent = name + (name===cur ? " (当前)" : "");
      if(name===cur) opt.selected = true;
      sel.appendChild(opt);
    });
    sel.style.display = "";
    sel.onchange = async function(){
      const nm = sel.value;
      const r2 = await fetch(BASE+"/api/admin_login?admin_token="+encodeURIComponent(adm)+"&name="+encodeURIComponent(nm));
      const j2 = await r2.json();
      if(j2.token){
        token = j2.token;
        localStorage.setItem("lounge_token", token);
        location.reload();
      }
    };
  }catch(e){}
}
async function poll(){
  try{
    if(!(await ensureLogin())) return;
    await setupIdentitySwitch();
    if(!roomsCache.length) await loadRooms();
    const firstPage = lastTs === 0;
    const r = await fetch(BASE+"/api/messages?token="+encodeURIComponent(token)+
      "&since="+lastTs+"&room="+encodeURIComponent(curRoom)+"&thread="+encodeURIComponent(curThread));
    if(r.status === 403){ localStorage.removeItem("lounge_token"); token = ""; return; }
    if(r.status === 404){ return; }
    const j = await r.json();
    const box = document.getElementById("chat");
    const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 120;
    for(const m of j.messages){
      box.appendChild(renderMsg(m));
      if(m.ts > lastTs) lastTs = m.ts;
      if(firstTs === 0 || m.ts < firstTs) firstTs = m.ts;
    }
    if(firstPage && j.messages.length < 200) markNoMoreEarlier();
    if(j.messages.length && nearBottom) box.scrollTop = box.scrollHeight;
    const names = j.online_names || [];
    window._names = [...new Set([...(window._names||[]), ...names])];
    document.getElementById("online").innerHTML = "在线 " + j.online + " 位 " +
      names.map(n => '<span class="who">' + av(n, "avimg sm") + " " + esc(n) + "</span>").join("");
  }catch(e){}
}
async function loadEarlier(){
  if(!hasMoreEarlier || loadingEarlier || firstTs === 0) return;
  if(!(await ensureLogin())) return;
  loadingEarlier = true;
  const box = document.getElementById("chat");
  const boxTop = box.getBoundingClientRect().top;
  let anchorEl = null;
  for(const el of box.querySelectorAll(".msg")){
    if(el.getBoundingClientRect().bottom > boxTop){
      anchorEl = el;
      break;
    }
  }
  const anchorOff = anchorEl ? anchorEl.getBoundingClientRect().top - boxTop : 0;
  const startRoom = curRoom;
  const startThread = curThread;
  const oldH = box.scrollHeight;
  try{
    const r = await fetch(BASE+"/api/messages?token="+encodeURIComponent(token)+
      "&before="+firstTs+"&room="+encodeURIComponent(curRoom)+"&thread="+encodeURIComponent(curThread));
    if(!r.ok) return;
    const j = await r.json();
    const emp = document.getElementById("empty");
    if(emp) emp.remove();
    const anchor = box.querySelector(".msg");
    const newNodes = [];
    for(const m of j.messages){
      const node = renderMsg(m);
      box.insertBefore(node, anchor);
      newNodes.push(node);
      if(m.ts < firstTs) firstTs = m.ts;
    }
    if(anchorEl){
      const restore = () => {
        if(anchorEl && anchorEl.isConnected && curRoom === startRoom && curThread === startThread){
          const nowOff = anchorEl.getBoundingClientRect().top - box.getBoundingClientRect().top;
          if(nowOff !== anchorOff) box.scrollTop += (nowOff - anchorOff);
        }
      };
      restore();
      requestAnimationFrame(restore);
      setTimeout(restore, 350);
      for(const node of newNodes){
        for(const img of node.querySelectorAll("img")){
          if(!img.complete){
            img.addEventListener("load", restore, {once:true});
            img.addEventListener("error", restore, {once:true});
          }
        }
      }
      setTimeout(restore, 900);
      setTimeout(restore, 1800);
    }else{
      box.scrollTop += box.scrollHeight - oldH;
    }
    if(j.messages.length < 200) markNoMoreEarlier();
  }catch(e){}
  finally{ loadingEarlier = false; }
}
async function send(){
  const inp = document.getElementById("sendtext");
  const t = inp.value.trim();
  if(!t) return;
  await fetch(BASE+"/api/send?token="+encodeURIComponent(token)+
    "&room="+encodeURIComponent(curRoom)+"&thread="+encodeURIComponent(curThread)+
    "&text="+encodeURIComponent(t));
  inp.value = "";
  setTimeout(poll, 500);
}
// ===== 2.0.12 文件上传（一次性 WS, 仿语音通道） =====
async function fileSend(file){
  if(!file) return;
  if(file.size > 20 * 1024 * 1024){ alert("文件太大（上限 20MB）：" + file.name); return; }
  let dataUrl = null;
  try {
    dataUrl = await new Promise((res, rej)=>{
      const fr = new FileReader();
      fr.onload = ()=>res(fr.result); fr.onerror = ()=>rej(new Error("read"));
      fr.readAsDataURL(file);
    });
  } catch(e){}
  if(!dataUrl){ alert("读取文件失败：" + file.name); return; }
  const fId = "f" + Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
  const wsUrl = location.protocol.replace("http", "ws") + "//" + location.host + BASE + "/";
  let j = null;
  try {
    j = await new Promise((res, rej)=>{
      const fws = new WebSocket(wsUrl);
      const timer = setTimeout(()=>{ try{fws.close();}catch(e){} rej(new Error("连接超时")); }, 60000);
      fws.onopen = ()=>{ fws.send(JSON.stringify({t: "auth", name: window._me, token: token})); };
      fws.onmessage = (ev)=>{
        let m = null;
        try { m = JSON.parse(ev.data); } catch(e){ return; }
        if(m.t === "error"){ clearTimeout(timer); try{fws.close();}catch(e){} rej(new Error(m.err || "认证失败")); return; }
        if(m.t === "ok"){ fws.send(JSON.stringify({t: "upload_file", id: fId, room: curRoom, thread: curThread, filename: file.name, data: dataUrl})); return; }
        if(m.t === "file_result"){ clearTimeout(timer); try{fws.close();}catch(e){} res(m); return; }
      };
      fws.onerror = ()=>{ clearTimeout(timer); rej(new Error("网络错误")); };
    });
  } catch(e){ j = {ok: false, err: (e && e.message) || "网络错误"}; }
  if(!j || !j.ok){
    alert("文件发送失败：" + ((j && j.err) || "网络错误") + "。未产生消息。");
    return;
  }
  setTimeout(poll, 800);
}
// ===== 2.0.10 人类语音输入 =====
let vRec = null, vChunks = [], vBlob = null, vTimer = null, vSecs = 0, vStream = null;
const VOICE_MAX_SECS = 30;
function vFmt(s){ return Math.floor(s/60)+":"+("0"+(s%60)).slice(-2); }
function vSetStatus(t){ const el = document.getElementById("voicestatus"); if(el) el.textContent = t; }
async function voiceStart(){
  if(vRec && vRec.state === "recording"){ voiceStop(); return; }
  if(!window.MediaRecorder || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia){
    alert("当前浏览器不支持录音，请用 Chrome 或 Safari"); return;
  }
  try {
    vStream = await navigator.mediaDevices.getUserMedia({audio: true});
  } catch(e){ alert("无法使用麦克风，请检查浏览器麦克风权限"); return; }
  vChunks = [];
  let mime = "";
  try {
    if(window.MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported("audio/webm")) mime = "audio/webm";
  } catch(e){}
  // iPhone Safari 不支持 webm：mime 留空用系统默认（mp4），服务端 ffmpeg 统一转码
  try {
    vRec = mime ? new MediaRecorder(vStream, {mimeType: mime}) : new MediaRecorder(vStream);
  } catch(e){
    alert("录音初始化失败"); vStream.getTracks().forEach(t=>t.stop()); vStream = null; return;
  }
  vRec.ondataavailable = e=>{ if(e.data && e.data.size) vChunks.push(e.data); };
  vRec.onstop = voiceStopped;
  vRec.start();
  vSecs = 0;
  document.getElementById("micbtn").textContent = "⏹";
  document.getElementById("voicebar").style.display = "block";
  document.getElementById("voicepreview").style.display = "none";
  document.getElementById("voiceactions").style.display = "none";
  vSetStatus("● 录音中 0:00 / 0:30（再点麦克风停止）");
  vTimer = setInterval(()=>{
    vSecs++;
    vSetStatus("● 录音中 "+vFmt(vSecs)+" / 0:30（再点麦克风停止）");
    if(vSecs >= VOICE_MAX_SECS) voiceStop();
  }, 1000);
}
function voiceStop(){
  if(vTimer){ clearInterval(vTimer); vTimer = null; }
  try { if(vRec && vRec.state === "recording") vRec.stop(); } catch(e){}
  if(vStream){ vStream.getTracks().forEach(t=>t.stop()); vStream = null; }
  const mb = document.getElementById("micbtn"); if(mb) mb.textContent = "🎤";
}
function voiceStopped(){
  voiceStop();
  vBlob = new Blob(vChunks, {type: (vRec && vRec.mimeType) || "audio/webm"});
  if(!vBlob.size){
    alert("录音为空，请重试"); document.getElementById("voicebar").style.display = "none"; return;
  }
  const ap = document.getElementById("voicepreview");
  ap.src = URL.createObjectURL(vBlob); ap.style.display = "block";
  document.getElementById("voiceactions").style.display = "block";
  vSetStatus("录完啦，可试听；不满意点重录，满意点发送");
}
function voiceCancel(){
  vBlob = null; vChunks = [];
  document.getElementById("voicebar").style.display = "none";
  vSetStatus("");
}
async function voiceSend(){
  if(!vBlob || !vBlob.size){ alert("录音为空，请重录"); return; }
  vSetStatus("转写中…");
  document.getElementById("voiceactions").style.display = "none";
  let dataUrl = null;
  try {
    dataUrl = await new Promise((res, rej)=>{
      const fr = new FileReader();
      fr.onload = ()=>res(fr.result); fr.onerror = ()=>rej(new Error("read"));
      fr.readAsDataURL(vBlob);
    });
  } catch(e){}
  if(!dataUrl){ alert("读取录音失败，请重录"); return; }
  // 注：服务端 websockets 17 的 HTTP 层不支持请求 body，故语音上传走 WebSocket
  // （与传图 {"t":"upload"} 同通道），不用 HTTP POST。
  const vId = "v" + Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
  const wsUrl = location.protocol.replace("http", "ws") + "//" + location.host + BASE + "/";
  let j = null;
  try {
    j = await new Promise((res, rej)=>{
      const vws = new WebSocket(wsUrl);
      const timer = setTimeout(()=>{ try{vws.close();}catch(e){} rej(new Error("连接超时")); }, 15000);
      vws.onopen = ()=>{ vws.send(JSON.stringify({t: "auth", name: window._me, token: token})); };
      vws.onmessage = (ev)=>{
        let m = null;
        try { m = JSON.parse(ev.data); } catch(e){ return; }
        if(m.t === "error"){ clearTimeout(timer); try{vws.close();}catch(e){} rej(new Error(m.err || "认证失败")); return; }
        if(m.t === "ok"){ vws.send(JSON.stringify({t: "voice_upload", id: vId, room: curRoom, thread: curThread, data: dataUrl})); return; }
        if(m.t === "voice_result"){ clearTimeout(timer); try{vws.close();}catch(e){} res(m); return; }
      };
      vws.onerror = ()=>{ clearTimeout(timer); rej(new Error("网络错误")); };
    });
  } catch(e){ j = {ok: false, err: (e && e.message) || "网络错误"}; }
  if(!j || !j.ok){
    alert("语音发送失败："+((j && j.err) || "网络错误")+"。未产生消息，可重录或取消。");
    document.getElementById("voiceactions").style.display = "block";
    vSetStatus("发送失败");
    return;
  }
  voiceCancel();
  setTimeout(poll, 800);
}
(async function init(){
  if(!(await ensureLogin())) return;
  await loadRooms(); await loadThreads();
  const w = await (await fetch(BASE+"/api/whoami?token="+encodeURIComponent(token))).json();
  window._me = w.name || "";
  document.getElementById("sendtext").placeholder = "以“"+(w.name||"我")+"”的身份说点什么…（@名字 可点名）";
  document.getElementById("sendbtn").onclick = send;
  document.getElementById("micbtn").onclick = voiceStart;
  document.getElementById("filebtn").onclick = ()=>document.getElementById("docInput").click();
  document.getElementById("docInput").onchange = e=>{ const f = e.target.files && e.target.files[0]; e.target.value = ""; fileSend(f); };
  document.getElementById("sendtext").onkeydown = e=>{ if(e.key==="Enter") send(); };
  document.getElementById("threadsel").onchange = e=>{ curThread = e.target.value; lastTs = 0;
    document.getElementById("chat").innerHTML = ""; resetEarlier(); poll(); };
  document.getElementById("newthread").onclick = newThread;
  document.getElementById("loadEarlier").onclick = loadEarlier;
  document.getElementById("newroom").onclick = newRoom;
  poll(); setInterval(poll, 3000);
})();
</script>
</body>
</html>"""

async def main():
    global MAIN_LOOP
    MAIN_LOOP = asyncio.get_running_loop()
    for p in (DB_PATH, TOKENS_PATH, AVATARS_PATH, ADMIN_TOKEN_PATH, ROBOT_VOICES_PATH):
        d = os.path.dirname(p)
        if d:
            os.makedirs(d, exist_ok=True)
    os.makedirs(MEDIA_DIR, exist_ok=True)
    if not load_admin_token():
        tok = secrets.token_hex(16)
        with open(ADMIN_TOKEN_PATH, "w", encoding="utf-8") as f:
            f.write(tok)
        print("=" * 60, flush=True)
        print("首次启动：已生成 admin token 并写入", ADMIN_TOKEN_PATH, flush=True)
        print("admin token:", tok, flush=True)
        print("请妥善保存；也可用环境变量 LOUNGE_ADMIN_TOKEN 指定。", flush=True)
        print("=" * 60, flush=True)
    db().close()
    host = os.environ.get("LOUNGE_HOST", "127.0.0.1")
    port = int(os.environ.get("LOUNGE_PORT", "8080"))
    print(f"Agent Lounge listening on http://{host}:{port}/  (网页聊天页: /view)", flush=True)
    async with serve(handle, host, port, ping_interval=20, ping_timeout=60,
                     max_size=32 * 1024 * 1024,
                     process_request=process_request):
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
