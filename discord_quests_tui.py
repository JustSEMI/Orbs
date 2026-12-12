"""Discord Quest Auto-Complete — TUI console. Pilih Legacy (CDP) atau Phoenix (pure API) di awal."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import queue
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
import msvcrt
import signal

CONFIG = {
    "cdp_port": 9222,
    "cdp_host": "127.0.0.1",
    "poll_interval_s": 1.5,
    "restart_wait_s": 25,
    "discord_exe": None,
    "js_path": None,
}

# Path relatif ke folder script, biar portable.
HERE = os.path.dirname(os.path.abspath(__file__))


def _local_appdata(kind: str) -> str:
    env = "LOCALAPPDATA" if kind == "local" else "APPDATA"
    v = os.environ.get(env, "").strip()
    if v:
        return v
    home = os.path.expanduser("~")
    return os.path.join(home, "AppData", "Local" if kind == "local" else "Roaming")

try:
    from rich.console import Console as _RichConsole
    from rich.text import Text as _RichText
    try:
        _console = _RichConsole(force_terminal=True, legacy_windows=False)
    except TypeError:
        _console = _RichConsole(force_terminal=True)
    _HAS_RICH = True
except Exception:
    _console = None
    _HAS_RICH = False

def get_js_path() -> str:
    env = os.environ.get("DISCORD_ORBS_JS", "").strip()
    if env:
        return env if os.path.isabs(env) else os.path.join(HERE, env)
    cfg = (CONFIG.get("js_path") or "").strip() if isinstance(CONFIG.get("js_path"), str) else CONFIG.get("js_path")
    if cfg:
        cfg = str(cfg)
        return cfg if os.path.isabs(cfg) else os.path.join(HERE, cfg)
    for name in ("discord_orbs.js", "Discord Orbs.js"):
        p = os.path.join(HERE, name)
        if os.path.exists(p):
            return p
    return os.path.join(HERE, "discord_orbs.js")


def _legacy_exe_candidates() -> list[str]:
    local = _local_appdata("local")
    out: list[str] = []
    for sub in ("Discord", "DiscordCanary", "DiscordPTB"):
        out.append(os.path.join(local, sub, f"{sub}.exe"))
    def _ver_key(name: str):
        try:
            return tuple(int(x) for x in name[4:].split(".") if x.isdigit())
        except Exception:
            return (0,)
    for sub in ("Discord", "DiscordCanary", "DiscordPTB"):
        base = os.path.join(local, sub)
        if not os.path.isdir(base):
            continue
        for name in sorted((n for n in os.listdir(base) if n.startswith("app-")), key=_ver_key, reverse=True):
            out.append(os.path.join(base, name, f"{sub}.exe"))
    # phoenix-*/Discord.exe sengaja tidak dimasukkan: itu Rust, bukan Electron.
    seen: set[str] = set()
    uniq: list[str] = []
    for p in out:
        k = os.path.normcase(os.path.abspath(p))
        if k not in seen:
            seen.add(k)
            uniq.append(p)
    return uniq


def find_discord_exe() -> str | None:
    cfg = CONFIG.get("discord_exe")
    if cfg:
        p = str(cfg)
        return p if os.path.isabs(p) else os.path.join(HERE, p)
    for c in _legacy_exe_candidates():
        if os.path.exists(c):
            return c
    return None


def discord_is_running() -> bool:
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Discord.exe", "/NH"],
            capture_output=True, text=True, timeout=10,
        ).stdout
        return "Discord.exe" in out
    except Exception:
        return False


def kill_discord() -> bool:
    try:
        subprocess.run(["taskkill", "/IM", "Discord.exe", "/F"],
                       capture_output=True, timeout=15)
        for _ in range(20):
            if not discord_is_running():
                return True
            time.sleep(0.5)
        return not discord_is_running()
    except Exception:
        return False


def launch_discord_with_cdp(exe: str, port: int) -> subprocess.Popen:
    args = [
        exe,
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
    ]
    stdout = subprocess.DEVNULL
    stderr = subprocess.DEVNULL
    return subprocess.Popen(args, stdout=stdout, stderr=stderr, close_fds=True)


def http_get_json(url: str, timeout: float = 3.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# Token Phoenix cuma di memori, tidak ditulis/dicetak.

def _ldb_varint(buf, pos):
    r = 0; s = 0
    while pos < len(buf):
        b = buf[pos]; pos += 1
        r |= (b & 0x7f) << s
        if not (b & 0x80):
            break
        s += 7
    return r, pos


def _ldb_snappy(data):
    n, pos = _ldb_varint(data, 0)
    out = bytearray()
    while pos < len(data):
        tag = data[pos]; pos += 1
        typ = tag & 0x03
        if typ == 0:
            ln = tag >> 2
            if ln < 60:
                ln += 1
            elif ln == 60:
                ln = data[pos] + 1; pos += 1
            elif ln == 61:
                ln = struct.unpack("<H", data[pos:pos+2])[0] + 1; pos += 2
            elif ln == 62:
                ln = int.from_bytes(data[pos:pos+3], "little") + 1; pos += 3
            else:
                ln = struct.unpack("<I", data[pos:pos+4])[0] + 1; pos += 4
            out += data[pos:pos+ln]; pos += ln
        elif typ == 1:
            ln = ((tag >> 2) & 0x7) + 4
            off = ((tag & 0xE0) << 3) | data[pos]; pos += 1
            for _ in range(ln):
                out.append(out[-off])
        elif typ == 2:
            ln = (tag >> 2) + 1
            off = struct.unpack("<H", data[pos:pos+2])[0]; pos += 2
            for _ in range(ln):
                out.append(out[-off])
        else:
            ln = (tag >> 2) + 1
            off = struct.unpack("<I", data[pos:pos+4])[0]; pos += 4
            for _ in range(ln):
                out.append(out[-off])
    return bytes(out)


def _ldb_blocks(data):
    footer = data[-48:]; pos = 0; handles = []
    for _ in range(2):
        off, pos = _ldb_varint(footer, pos)
        size, pos = _ldb_varint(footer, pos)
        handles.append((off, size))
    (_, _), (ioff, isize) = handles
    raw = data[ioff:ioff+isize]; ct = data[ioff+isize]
    idx = _ldb_snappy(raw) if ct == 1 else raw
    entries = []; p = 0; last = b""
    while p < len(idx):
        sh, p = _ldb_varint(idx, p); ns, p = _ldb_varint(idx, p); vl, p = _ldb_varint(idx, p)
        key = last[:sh] + idx[p:p+ns]; p += ns
        v = idx[p:p+vl]; p += vl; last = key; entries.append(v)
    for e in entries:
        off, q = _ldb_varint(e, 0); size, q = _ldb_varint(e, q)
        raw = data[off:off+size]; ct = data[off+size]
        try:
            yield _ldb_snappy(raw) if ct == 1 else raw
        except Exception:
            continue


def _ldb_parse_block(block):
    out = []; p = 0; last = b""
    if len(block) < 4:
        return out
    nr = struct.unpack("<I", block[-4:])[0]
    end = len(block) - 4 - 4 * nr
    while p < end:
        try:
            sh, p = _ldb_varint(block, p); ns, p = _ldb_varint(block, p); vl, p = _ldb_varint(block, p)
        except Exception:
            break
        key = last[:sh] + block[p:p+ns]; p += ns
        val = block[p:p+vl]; p += vl; last = key
        out.append((key, val))
    return out


def _ldb_dec_val(val):
    if not val:
        return ""
    if val[0] == 0:
        return val[1:].decode("utf-16-le", errors="replace")
    if val[0] == 1:
        return val[1:].decode("utf-8", errors="replace")
    return val.decode("utf-8", errors="replace")


def _phoenix_get_leveldb_token() -> str | None:
    import glob as _glob
    lvl = os.path.join(_local_appdata("roaming"), "Discord", "Local Storage", "leveldb")
    best = None
    for path in sorted(_glob.glob(os.path.join(lvl, "*.ldb"))):
        try:
            data = open(path, "rb").read()
        except Exception:
            continue
        for block in _ldb_blocks(data):
            for key, val in _ldb_parse_block(block):
                uk = key[:-8]
                rn = uk.split(b"\x00\x01", 1)[-1] if b"\x00\x01" in uk else uk
                try:
                    name = rn.decode("utf-16-le")
                except Exception:
                    name = rn.decode("utf-8", errors="replace")
                if name.strip().lower() == "token":
                    seq = struct.unpack("<Q", key[-8:])[0] >> 8 if len(key) >= 8 else 0
                    if best is None or seq > best[0]:
                        best = (seq, _ldb_dec_val(val))
    if not best:
        return None
    clean = best[1].strip()
    if clean.startswith('"') and clean.endswith('"'):
        try:
            clean = json.loads(clean)
        except Exception:
            clean = clean.strip('"')
    if ":" not in clean:
        return clean
    _, payload = clean.split(":", 1)
    blob = base64.b64decode(payload + "=" * (-len(payload) % 4))
    import ctypes
    from ctypes import wintypes

    class _BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    def _dpapi(data):
        bi = _BLOB(len(data), (ctypes.c_ubyte * len(data)).from_buffer_copy(data))
        bo = _BLOB()
        if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(bi), None, None, None, None, 0, ctypes.byref(bo)):
            raise OSError(ctypes.get_last_error())
        out = ctypes.string_at(bo.pbData, bo.cbData)
        ctypes.windll.kernel32.LocalFree(bo.pbData)
        return out

    ls_path = os.path.join(_local_appdata("roaming"), "Discord", "Local State")
    ls = json.load(open(ls_path, encoding="utf-8"))
    rk = base64.b64decode(ls["os_crypt"]["encrypted_key"])
    mk = _dpapi(rk[5:])
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    pt = AESGCM(mk).decrypt(blob[3:15], blob[15:], None)
    return pt.decode("utf-8").strip().strip('"')


class PhoenixApiError(Exception):
    def __init__(self, status, message=""):
        super().__init__(message or f"HTTP {status}")
        self.status = status


class PhoenixQuestApi:
    # Header Electron wajib, tanpa itu POST quest 401/40001 walau token valid.
    SUPPORTED = ("WATCH_VIDEO", "WATCH_VIDEO_ON_MOBILE", "PLAY_ON_DESKTOP", "STREAM_ON_DESKTOP", "PLAY_ACTIVITY", "ACHIEVEMENT_IN_ACTIVITY")
    PRIORITY = {"WATCH_VIDEO": 0, "WATCH_VIDEO_ON_MOBILE": 0, "PLAY_ACTIVITY": 1, "PLAY_ON_DESKTOP": 2, "STREAM_ON_DESKTOP": 3, "ACHIEVEMENT_IN_ACTIVITY": 4}
    PLATFORM_PRIORITY = [4, 2, 1, 3, 0]
    USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) discord/1.0.9215 Chrome/138.0.7204.251 Electron/37.6.0 Safari/537.36")

    def __init__(self, token: str):
        self._token = token
        self._ua = self.USER_AGENT
        import uuid as _uuid
        props = {
            "os": "Windows", "browser": "Discord Client", "release_channel": "stable",
            "client_version": "1.0.9215", "os_version": "10.0.19045", "os_arch": "x64",
            "app_arch": "x64", "system_locale": "en-US", "has_client_mods": False,
            "client_launch_id": str(_uuid.uuid4()), "browser_user_agent": self.USER_AGENT,
            "browser_version": "37.6.0", "os_sdk_version": "19045",
            "client_build_number": 471091, "native_build_number": 72186,
            "client_event_source": None,
        }
        self._super_props = base64.b64encode(json.dumps(props).encode()).decode()

    def close(self):
        self._token = ""

    def _call(self, method, path, body=None, timeout=20.0):
        url = "https://discord.com/api/v9" + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": self._token,
            "Content-Type": "application/json",
            "User-Agent": self._ua,
            "X-Super-Properties": self._super_props,
            "X-Discord-Locale": "en-US",
            "Origin": "https://discord.com",
            "Referer": "https://discord.com/channels/@me",
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", errors="replace")
                return r.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            raw = ""
            try:
                raw = e.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            raise PhoenixApiError(e.code, raw[:300])

    def me(self):
        _, me = self._call("GET", "/users/@me")
        return me

    def list_quests(self):
        # /quests/@me tidak selalu memuat sponsored quest baru (Werwulf cuma di Quest Home).
        _, data = self._call("GET", "/quests/@me")
        quests = []
        if isinstance(data, dict):
            quests = list(data.get("quests") or [])
        elif isinstance(data, list):
            quests = list(data)
        seen = {str(q.get("id")) for q in quests if isinstance(q, dict)}
        import uuid as _uuid

        def _collect(o, out):
            if isinstance(o, dict):
                if o.get("id") and ("config" in o or "task_config_v2" in o or "messages" in o):
                    out.append(o)
                for v in o.values():
                    _collect(v, out)
            elif isinstance(o, list):
                for v in o:
                    _collect(v, out)

        candidates = []
        for p in (3, 1, 5):
            hb = str(_uuid.uuid4()); ad = str(_uuid.uuid4())
            try:
                _, dec = self._call("GET", f"/quests/decision?placement={p}&client_heartbeat_session_id={hb}&client_ad_session_id={ad}")
                _collect(dec, candidates)
            except Exception:
                pass
            try:
                hb = str(_uuid.uuid4()); ad = str(_uuid.uuid4())
                _, dec2 = self._call("GET", f"/quests/get-decisions?placement={p}&num_decisions_requested=15&client_heartbeat_session_id={hb}&client_ad_session_id={ad}")
                _collect(dec2, candidates)
            except Exception:
                pass
        for dq in candidates:
            qid = str(dq.get("id") or "")
            if not qid or qid in seen:
                continue
            seen.add(qid)
            if "config" in dq and isinstance(dq.get("config"), dict) and ("task_config_v2" in dq["config"] or "taskConfigV2" in dq["config"] or "messages" in dq["config"]):
                quests.append(dq)
                continue
            try:
                _, cfg = self._call("GET", f"/quests/{qid}")
            except Exception:
                continue
            if isinstance(cfg, dict) and cfg.get("id"):
                quests.append({"id": qid, "config": cfg,
                               "user_status": dq.get("user_status") or dq.get("userStatus"),
                               "traffic_metadata_sealed": dq.get("traffic_metadata_sealed")})
        return quests

    @staticmethod
    def _tasks_of(cfg):
        tc = cfg.get("taskConfigV2") or cfg.get("taskConfig") or cfg.get("task_config_v2") or cfg.get("task_config") or {}
        tasks = tc.get("tasks") or {}
        if isinstance(tasks, list):
            out = {}
            for t in tasks:
                if isinstance(t, dict):
                    name = t.get("type") or t.get("taskType") or t.get("task_type") or t.get("name")
                    if name:
                        out[name] = t
            return out
        return tasks if isinstance(tasks, dict) else {}

    @classmethod
    def quest_info(cls, quest):
        cfg = quest.get("config") or {}
        us = quest.get("user_status") or quest.get("userStatus") or {}
        tasks = cls._tasks_of(cfg)
        task_name = next((t for t in cls.SUPPORTED if tasks.get(t) is not None), None)
        task_data = tasks.get(task_name) or {} if task_name else {}
        msgs = cfg.get("messages") or {}
        progress = us.get("progress") or {}
        done = 0
        if task_name and isinstance(progress, dict):
            v = progress.get(task_name) or {}
            done = v.get("value", 0) if isinstance(v, dict) else 0
        app_id = None
        app = cfg.get("application") or {}
        if isinstance(app, dict):
            app_id = app.get("id")
        if not app_id and isinstance(task_data, dict):
            apps = task_data.get("applications") or []
            if apps and isinstance(apps[0], dict):
                app_id = apps[0].get("id")
            app_id = app_id or task_data.get("applicationId") or task_data.get("application_id")
        return {
            "id": str(quest.get("id")),
            "questName": msgs.get("questName") or msgs.get("quest_name") or "(tanpa nama)",
            "taskName": task_name,
            "taskData": task_data,
            "applicationId": str(app_id) if app_id else None,
            "secondsNeeded": int(task_data.get("target") or task_data.get("threshold") or 0) if isinstance(task_data, dict) else 0,
            "secondsDone": int(done or 0),
            "orbs": cls._orbs(cfg),
            "enrolled": bool(us.get("enrolled_at") or us.get("enrolledAt")),
            "completed": bool(us.get("completed_at") or us.get("completedAt")),
            "claimed": bool(us.get("claimed_at") or us.get("claimedAt")),
            "expiresAt": cfg.get("expiresAt") or cfg.get("expires_at"),
            "userStatus": us,
            "config": cfg,
        }

    @staticmethod
    def _orbs(cfg):
        rc = cfg.get("rewardsConfig") or cfg.get("rewards_config") or {}
        rewards = rc.get("rewards") if isinstance(rc, dict) else None
        if not isinstance(rewards, list):
            rewards = cfg.get("rewards") or []
        total = 0
        for r in rewards if isinstance(rewards, list) else []:
            if not isinstance(r, dict):
                continue
            if r.get("type") is not None and int(r.get("type")) != 4:
                continue
            amt = r.get("orbQuantity", r.get("orb_quantity", r.get("orbs", 0)))
            if isinstance(amt, (int, float)) and amt > 0:
                total += int(amt)
        return total

    def scan(self):
        now = time.time() * 1000
        items = []
        for q in self.list_quests():
            info = self.quest_info(q)
            if info["completed"]:
                continue
            exp = info["expiresAt"]
            if exp:
                try:
                    from datetime import datetime, timezone
                    exp_ms = datetime.fromisoformat(str(exp).replace("Z", "+00:00")).timestamp() * 1000
                    if exp_ms <= now:
                        continue
                except Exception:
                    pass
            if not info["taskName"]:
                continue
            items.append({
                "id": info["id"], "questName": info["questName"], "taskName": info["taskName"],
                "orbs": info["orbs"], "secondsNeeded": info["secondsNeeded"],
                "secondsDone": info["secondsDone"], "expiresAt": info["expiresAt"],
                "enrolled": info["enrolled"],
            })
        items.sort(key=lambda i: (-i["orbs"], self.PRIORITY.get(i["taskName"], 99)))
        return items

    def _with_retry(self, fn, label, stop_check):
        last = None
        for attempt in range(1, 4):
            if stop_check():
                raise PhoenixApiError(0, "stopped")
            try:
                return fn()
            except PhoenixApiError as e:
                last = e
                if e.status in (401, 403, 404) or attempt == 3:
                    break
                wait = 1.0 * (2 ** (attempt - 1))
                clog(f"{label} gagal (attempt {attempt}/3), retry dalam {wait:.0f}s...", "err")
                if stop_check():
                    break
                time.sleep(wait)
        raise last or PhoenixApiError(0, label)

    def ensure_enrolled(self, quest_id, stop_check, quest=None):
        body = {"location": 11, "is_targeted": False, "metadata_raw": None}
        # Blob sealed server dikirim balik apa adanya, seperti client asli.
        if isinstance(quest, dict):
            for k in ("traffic_metadata_raw", "traffic_metadata_sealed"):
                if quest.get(k) is not None:
                    body[k] = quest[k]
        _, data = self._with_retry(
            lambda: self._call("POST", f"/quests/{quest_id}/enroll", body), "enroll", stop_check)
        return data or {}

    # Claim butuh body persis client asli; captcha dari server tidak bisa di-bypass pure API.
    def claim_reward(self, quest_id, cfg, stop_check, quest=None):
        body = {"platform": 0, "location": 11, "is_targeted": False, "metadata_sealed": None}
        if isinstance(quest, dict) and quest.get("traffic_metadata_sealed") is not None:
            body["traffic_metadata_sealed"] = quest["traffic_metadata_sealed"]
        try:
            _, data = self._call("POST", f"/quests/{quest_id}/claim-reward", body)
        except PhoenixApiError as e:
            txt = str(e)
            payload = {}
            try:
                payload = json.loads(txt[txt.index("{"):]) if "{" in txt else {}
            except Exception:
                payload = {}
            if e.status == 400 and ("captcha_key" in payload or "captcha_sitekey" in payload):
                clog("Claim kena captcha Discord. Buka halaman Quests di Discord lalu klik Claim manual 1x, reward langsung masuk.", "err")
                return False
            raise
        errors = (data or {}).get("errors") if isinstance(data, dict) else None
        if isinstance(errors, list) and errors:
            return False
        if isinstance(data, dict) and (data.get("captcha_key") or data.get("captcha_sitekey")):
            clog("Claim kena captcha Discord. Buka halaman Quests di Discord lalu klik Claim manual 1x, reward langsung masuk.", "err")
            return False
        claimed_at = None
        if isinstance(data, dict):
            us = data.get("user_status") or data
            if isinstance(us, dict):
                claimed_at = us.get("claimed_at") or us.get("claimedAt")
        return bool(claimed_at)

    def watch_video(self, info, stop_check, on_progress):
        qid = info["id"]
        needed = info["secondsNeeded"]
        done = float(info["secondsDone"])
        chunk = 7.0
        completed = False
        for _ in range(100000):
            if stop_check() or done >= needed:
                break
            step = min(chunk, needed - done)
            if stop_check():
                break
            time.sleep(step)
            if stop_check():
                break
            ts = min(needed, done + step + 0.5)
            _, data = self._with_retry(
                lambda ts=ts: self._call("POST", f"/quests/{qid}/video-progress", {"timestamp": ts}),
                "video-progress", stop_check)
            done = ts
            on_progress(int(done), needed)
            if isinstance(data, dict) and data.get("completed_at"):
                completed = True
                break
        if not completed and not stop_check() and done >= needed:
            self._with_retry(
                lambda: self._call("POST", f"/quests/{qid}/video-progress", {"timestamp": needed}),
                "video-progress final", stop_check)
        return not stop_check()

    def heartbeat_loop(self, info, body_fn, stop_check, on_progress):
        qid = info["id"]
        needed = info["secondsNeeded"]
        while not stop_check():
            _, data = self._with_retry(
                lambda: self._call("POST", f"/quests/{qid}/heartbeat", body_fn(False)),
                "heartbeat", stop_check)
            prog = None
            if isinstance(data, dict):
                p = ((data.get("progress") or {}).get(info["taskName"]) or {})
                if isinstance(p, dict):
                    prog = p.get("value")
                if prog is None:
                    us = data.get("user_status") or data.get("userStatus") or {}
                    pp = us.get("progress") or {}
                    vv = pp.get(info["taskName"]) or {}
                    prog = vv.get("value") if isinstance(vv, dict) else None
            if prog is not None:
                on_progress(int(prog), needed)
                if int(prog) >= needed:
                    try:
                        self._with_retry(
                            lambda: self._call("POST", f"/quests/{qid}/heartbeat", body_fn(True)),
                            "heartbeat terminal", stop_check)
                    except Exception:
                        pass
                    return True
            if stop_check():
                break
            time.sleep(20)
        return False

    def play_desktop(self, info, stop_check, on_progress):
        app_id = info["applicationId"]
        if not app_id:
            return False
        return self.heartbeat_loop(info, lambda term: {"application_id": str(app_id), "terminal": bool(term)}, stop_check, on_progress)

    def play_activity(self, info, channel_id, stop_check, on_progress):
        if not channel_id:
            return False
        key = f"call:{channel_id}:1"
        return self.heartbeat_loop(info, lambda term: {"stream_key": key, "terminal": bool(term)}, stop_check, on_progress)

    def stream_desktop(self, info, stop_check, on_progress):
        app_id = info["applicationId"]
        if not app_id:
            return False
        return self.heartbeat_loop(info, lambda term: {"application_id": str(app_id), "terminal": bool(term)}, stop_check, on_progress)

    # Achievement butuh OAuth ke app quest lalu progress ke discordsays.com; heartbeat ke Discord ditolak 403.
    def achievement_bypass(self, info, stop_check, on_progress):
        app_id = str(info.get("applicationId") or "")
        if not app_id.isdigit():
            clog("Achievement: application_id tidak valid.", "err")
            return False
        qid = str(info["id"])
        target = int(info["secondsNeeded"])
        pre_ids = None
        auth_started = False

        def grants():
            _, data = self._call("GET", "/oauth2/tokens")
            body = data if isinstance(data, list) else (data or {}).get("body", data)
            return body if isinstance(body, list) else []

        def cleanup():
            if pre_ids is None or not auth_started:
                return
            try:
                for g in grants():
                    gid = str(g.get("id") or "")
                    app = g.get("application") or {}
                    if gid and gid not in pre_ids and str(app.get("id") or "") == app_id:
                        try:
                            self._call("DELETE", f"/oauth2/tokens/{gid}")
                        except Exception:
                            pass
            except Exception:
                pass

        try:
            before = grants()
            pre_ids = {str(t.get("id")) for t in before if isinstance(t, dict) and str((t.get("application") or {}).get("id") or "") == app_id}
        except Exception as e:
            clog(f"Achievement: snapshot OAuth grant gagal, bypass dibatalkan: {e}", "err")
            return False

        try:
            if stop_check():
                return False
            from urllib.parse import quote, urlencode, urlparse, parse_qs
            q = urlencode({
                "response_type": "code", "client_id": app_id,
                "scope": "identify applications.commands applications.entitlements",
            })
            auth_started = True
            _, auth = self._call("POST", f"/oauth2/authorize?{q}", {
                "permissions": "0", "authorize": True, "integration_type": 1,
                "location_context": {"guild_id": "10000", "channel_id": "10000", "channel_type": 10000},
            })
            location = (auth or {}).get("location") if isinstance(auth, dict) else None
            if not location:
                clog("Achievement: /oauth2/authorize tanpa location.", "err")
                return False
            code = (parse_qs(urlparse(location).query).get("code") or [None])[0]
            if not code:
                clog("Achievement: code OAuth tidak ketemu.", "err")
                return False
            if stop_check():
                return False
            _, ticket = self._call("POST", f"/applications/{app_id}/proxy-tickets", {})
            proxy_ticket = (ticket or {}).get("ticket") if isinstance(ticket, dict) else None
            if not proxy_ticket:
                clog("Achievement: proxy ticket kosong.", "err")
                return False
            referrer = f"https://{app_id}.discordsays.com/?instance_id=example-cl-instance&platform=desktop&discord_proxy_ticket={quote(str(proxy_ticket), safe='')}"

            def ds_post(path, headers, payload):
                req = urllib.request.Request(f"https://{app_id}.discordsays.com{path}",
                    data=json.dumps(payload).encode(), method="POST",
                    headers={"Content-Type": "application/json", **headers})
                try:
                    with urllib.request.urlopen(req, timeout=20) as r:
                        return r.status, r.read().decode(errors="replace")
                except urllib.error.HTTPError as e:
                    try:
                        txt = e.read().decode(errors="replace")
                    except Exception:
                        txt = ""
                    raise PhoenixApiError(e.code, txt[:300])

            st, body = ds_post("/.proxy/acf/authorize",
                {"X-Auth-Token": "", "X-Discord-Quest-ID": qid, "Referer": referrer}, {"code": code})
            try:
                ds_token = json.loads(body).get("token")
            except Exception:
                ds_token = None
            if not ds_token:
                clog(f"Achievement: discordsays authorize HTTP {st} {body[:200]}", "err")
                return False
            if stop_check():
                return False
            st, body = ds_post("/.proxy/acf/quest/progress",
                {"X-Auth-Token": ds_token, "X-Discord-Quest-ID": qid, "Referer": referrer},
                {"progress": target, "quest_id": qid})
            on_progress(target, target)
            _codex_line(f"discordsays progress HTTP {st}", "dim")
            return True
        except PhoenixApiError as e:
            clog(f"Achievement bypass gagal HTTP {e.status}: {e}", "err")
            return False
        except Exception as e:
            clog(f"Achievement bypass gagal: {e}", "err")
            return False
        finally:
            cleanup()

    def achievement(self, info, channel_id, stop_check, on_progress):
        ok = False
        if channel_id and info.get("applicationId"):
            key = f"call:{channel_id}:1"
            beat = {"stream_key": key, "application_id": str(info["applicationId"]), "terminal": False}
            fails = 0
            needed = int(info["secondsNeeded"])
            done = int(info["secondsDone"])
            while not stop_check() and done < needed and fails < 3:
                try:
                    _, data = self._with_retry(
                        lambda: self._call("POST", f"/quests/{info['id']}/heartbeat", beat),
                        "achievement heartbeat", stop_check)
                    p = ((data.get("progress") or {}).get(info["taskName"]) or {}) if isinstance(data, dict) else {}
                    v = p.get("value") if isinstance(p, dict) else None
                    if isinstance(v, (int, float)):
                        done = int(v)
                        on_progress(done, needed)
                    if done >= needed:
                        ok = True
                        break
                    fails = 0
                except PhoenixApiError as e:
                    if e.status in (400, 401, 403, 404, 409, 410):
                        break
                    fails += 1
                except Exception:
                    break
                if stop_check():
                    break
                time.sleep(20)
        if ok:
            return ok
        if stop_check():
            return False
        clog("Heartbeat achievement tidak diterima, coba Discord Says bypass...", "err")
        return self.achievement_bypass(info, stop_check, on_progress)

    def vocal_channel_id(self, token_owner_id=None):
        try:
            _, chans = self._call("GET", "/users/@me/channels")
            if isinstance(chans, list):
                for c in chans:
                    if isinstance(c, dict) and c.get("id"):
                        return str(c["id"])
        except Exception:
            pass
        try:
            _, guilds = self._call("GET", "/users/@me/guilds")
            if isinstance(guilds, list):
                for g in guilds:
                    if not isinstance(g, dict) or not g.get("id"):
                        continue
                    try:
                        _, chs = self._call("GET", f"/guilds/{g['id']}/channels")
                    except Exception:
                        continue
                    if isinstance(chs, list):
                        for c in chs:
                            if isinstance(c, dict) and c.get("type") == 2 and c.get("id"):
                                return str(c["id"])
        except Exception:
            pass
        return None



def cdp_targets(port: int, host: str = "127.0.0.1"):
    url = f"http://{host}:{port}/json/list"
    data = http_get_json(url)
    pages = [t for t in data if t.get("type") == "page"]
    for t in pages:
        u = (t.get("url") or "")
        if "discord.com" in u or "discordapp.com" in u:
            return t
    return pages[0] if pages else None


def wait_for_cdp(port: int, host: str, wait_s: float, log):
    deadline = time.time() + wait_s
    last_err = None
    while time.time() < deadline:
        try:
            t = cdp_targets(port, host)
            if t and t.get("webSocketDebuggerUrl"):
                return t
        except Exception as e:  # HTTPError / URLError / timeout
            last_err = e
        time.sleep(1.0)
    log(f"CDP tidak siap dalam {wait_s}s. Error terakhir: {last_err}", "err")
    return None


# WebSocket client (stdlib). CDP butuh masking + ping/pong, makanya ditulis manual.
class WSClosed(Exception):
    pass


class WSClient:
    """Minimal WebSocket client cukup untuk CDP: text frame, ping/pong, masking."""

    def __init__(self, url: str, timeout: float = 10.0):
        assert url.startswith("ws://")
        rest = url[5:]
        hostport, _, path = rest.partition("/")
        path = "/" + path
        if ":" in hostport:
            host, port_s = hostport.rsplit(":", 1)
            port = int(port_s)
        else:
            host, port = hostport, 80

        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self._buf = b""

        key = base64.b64encode(os.urandom(16)).decode()
        headers = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {hostport}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        self.sock.sendall(headers.encode())
        resp = self._read_until(b"\r\n\r\n")
        if b"101" not in resp.split(b"\r\n")[0]:
            raise RuntimeError(f"WebSocket upgrade gagal: {resp[:200]!r}")

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise WSClosed("koneksi tertutup")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _read_until(self, sep: bytes) -> bytes:
        while sep not in self._buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise WSClosed("koneksi tertutup saat handshake")
            self._buf += chunk
        idx = self._buf.index(sep) + len(sep)
        out, self._buf = self._buf[:idx], self._buf[idx:]
        return out

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        header = bytes([0x81])  # FIN + text
        ln = len(payload)
        if ln < 126:
            header += bytes([0x80 | ln])
        elif ln < 65536:
            header += bytes([0x80 | 126]) + struct.pack("!H", ln)
        else:
            header += bytes([0x80 | 127]) + struct.pack("!Q", ln)
        header += mask
        self.sock.sendall(header + masked)

    def recv_text(self, timeout: float | None = None) -> str:
        if timeout is not None:
            self.sock.settimeout(timeout)
        frags = []
        while True:
            b0, b1 = self._read_exact(2)
            fin = b0 & 0x80
            opcode = b0 & 0x0F
            masked = b1 & 0x80
            ln = b1 & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", self._read_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else None
            payload = self._read_exact(ln) if ln else b""
            if mask:
                payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))

            if opcode == 0x8:  # close
                raise WSClosed("server menutup koneksi (close frame)")
            if opcode == 0x9:  # ping -> pong
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in (0x1, 0x0):  # text / continuation
                frags.append(payload)
                if fin:
                    return b"".join(frags).decode("utf-8", errors="replace")
                continue
            if fin:
                return ""

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        header = bytes([0x80 | opcode])
        ln = len(payload)
        if ln < 126:
            header += bytes([0x80 | ln])
        elif ln < 65536:
            header += bytes([0x80 | 126]) + struct.pack("!H", ln)
        else:
            header += bytes([0x80 | 127]) + struct.pack("!Q", ln)
        header += mask
        try:
            self.sock.sendall(header + masked)
        except OSError:
            pass

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


class CDPClient:
    def __init__(self, ws_url: str):
        self.ws = WSClient(ws_url)
        self._id = 0
        self._lock = threading.Lock()
        self.on_console = None  # callback(text: str)
        self._pending: dict[int, queue.Queue] = {}
        self._closed = threading.Event()
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self):
        try:
            while not self._closed.is_set():
                try:
                    raw = self.ws.recv_text(timeout=30)
                except socket.timeout:
                    continue
                except (WSClosed, OSError):
                    break
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if "id" in msg and msg["id"] in self._pending:
                    self._pending[msg["id"]].put_nowait(msg)
                elif msg.get("method") == "Runtime.consoleAPICalled" and self.on_console:
                    try:
                        txt = self._format_console(msg.get("params", {}))
                        if txt:
                            self.on_console(txt)
                    except Exception:
                        pass
        finally:
            self._closed.set()
            for q in list(self._pending.values()):
                q.put_nowait({"error": {"message": "koneksi CDP tertutup"}})

    @staticmethod
    def _format_console(params) -> str:
        # Cuma [Quests] yang lolos, log internal Discord dibuang semua.
        args = params.get("args", [])
        raw_parts = []
        for a in args:
            if a.get("type") == "string":
                raw_parts.append(a.get("value", ""))
            elif "value" in a:
                raw_parts.append(str(a["value"]))
            elif a.get("description"):
                raw_parts.append(str(a["description"]))
            else:
                raw_parts.append(f"<{a.get('type', '?')}>")
        raw = " ".join(raw_parts)
        if "[Quests]" not in raw:
            return ""
        keep = []
        for a, part in zip(args, raw_parts):
            if a.get("type") == "string" and re.match(r"^(color|background|font|padding|margin)", part.strip()):
                continue
            keep.append(part)
        text = " ".join(keep)
        text = text.replace("%c[Quests]%c", "[Quests]").replace("%c", "")
        text = " ".join(text.split()).strip()
        text = text.replace("[Quests] ", "", 1).strip() or text
        if len(text) > 180:
            text = text[:177] + "..."
        return text

    def call(self, method: str, params: dict | None = None, timeout: float = 30.0):
        with self._lock:
            self._id += 1
            call_id = self._id
        q: queue.Queue = queue.Queue(maxsize=1)
        self._pending[call_id] = q
        payload = {"id": call_id, "method": method, "params": params or {}}
        self.ws.send_text(json.dumps(payload))
        try:
            msg = q.get(timeout=timeout)
        except queue.Empty:
            self._pending.pop(call_id, None)
            raise TimeoutError(f"CDP timeout: {method}")
        self._pending.pop(call_id, None)
        if "error" in msg:
            raise RuntimeError(f"CDP {method} error: {msg['error']}")
        return msg.get("result", {})

    def eval_js(self, expression: str, timeout: float = 30.0):
        # awaitPromise wajib, kalau tidak expression async balas {} kosong.
        result = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
        )
        if "exceptionDetails" in result:
            exc = result["exceptionDetails"]
            desc = (
                exc.get("exception", {}).get("description")
                or exc.get("text")
                or "exception"
            )
            raise RuntimeError(f"JS exception:\n{desc}")
        return result.get("result", {}).get("value")

    def close(self):
        self._closed.set()
        self.ws.close()


def _ts() -> str:
    return time.strftime("%H:%M:%S")


_ANSI_ON = "\x1b[1m"
_ANSI_OFF = "\x1b[0m"
_ANSI_DIM = "\x1b[2m"
_ANSI_WHITE = "\x1b[37m"
_ANSI_GRAY = "\x1b[90m"
_ANSI_GREEN = "\x1b[32m"
_ANSI_RED = "\x1b[31m"
_USE_ANSI = os.environ.get("TERM") not in (None, "", "dumb") or sys.platform == "win32"


def _rich_print(text_obj) -> None:
    if _HAS_RICH and _console is not None:
        _console.print(text_obj)
    else:
        print(str(text_obj), flush=True)


def _codex_header() -> None:
    if _HAS_RICH:
        from rich.text import Text as _T

        head = _T()
        head.append("Discord Quests CLI  ", style="bold white")
        head.append("Discord Orbs", style="#8E8E8E")
        _console.print(head)
        _console.print()
        _console.print(_T(" ██████╗ ██████╗ ██████╗ ███████╗", style="bold white"))
        _console.print(_T("██╔═══██╗██╔══██╗██╔══██╗██╔════╝", style="bold white"))
        _console.print(_T("██║   ██║██████╔╝██████╔╝███████╗", style="bold white"))
        _console.print(_T("██║   ██║██╔══██╗██╔══██╗╚════██║", style="bold white"))
        _console.print(_T("╚██████╔╝██║  ██║██████╔╝███████║", style="bold white"))
        _console.print(_T(" ╚═════╝ ╚═╝  ╚═╝╚═════╝ ╚══════╝", style="bold white"))
        _console.print(_T("by JustSEMI — use at your own risk", style="#8E8E8E"))
    else:
        w = _ANSI_WHITE if _USE_ANSI else ""
        b = _ANSI_ON if _USE_ANSI else ""
        d = _ANSI_DIM if _USE_ANSI else ""
        x = _ANSI_OFF if _USE_ANSI else ""
        print(f"{b}{w}Discord Quests CLI{x}  {d}Discord Orbs{x}", flush=True)
        print("", flush=True)
        for line in (
            " ██████╗ ██████╗ ██████╗ ███████╗",
            "██╔═══██╗██╔══██╗██╔══██╗██╔════╝",
            "██║   ██║██████╔╝██████╔╝███████╗",
            "██║   ██║██╔══██╗██╔══██╗╚════██║",
            "╚██████╔╝██║  ██║██████╔╝███████║",
            " ╚═════╝ ╚═╝  ╚═╝╚═════╝ ╚══════╝",
        ):
            print(f"{b}{w}{line}{x}", flush=True)
        g = _ANSI_GRAY if _USE_ANSI else ""
        print(f"{g}by JustSEMI — use at your own risk{x}", flush=True)


def _codex_status(text: str) -> None:
    if _HAS_RICH:
        from rich.text import Text as _T

        t = _T()
        t.append("• ", style="white")
        t.append(text, style="white")
        _console.print(t)
    else:
        print(f"• {text}", flush=True)


def _codex_line(text: str, kind: str = "info") -> None:
    if _HAS_RICH:
        from rich.text import Text as _T

        t = _T()
        t.append("│ ", style="#8E8E8E")
        if kind == "pass":
            t.append("✓ ", style="#22C55E")
            t.append(text, style="white")
        elif kind == "done":
            t.append("✓ ", style="#22C55E")
            t.append(text, style="white")
        elif kind == "err":
            t.append("✗ ", style="#EF4444")
            t.append(text, style="white")
        elif kind == "dim":
            t.append(text, style="#8E8E8E")
        else:
            t.append(text, style="white")
        _console.print(t)
    else:
        if kind == "pass" or kind == "done":
            print(f"│ ✓ {text}", flush=True)
        elif kind == "err":
            print(f"│ ✗ {text}", flush=True)
        else:
            print(f"│ {text}", flush=True)



def _fmt_mmss(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 60}:{s % 60:02d}"


def _codex_progress(label: str, value: int, target: int, width: int = 30) -> None:
    val = max(0, int(value))
    tgt = max(0, int(target))
    pct = min(100, int(val * 100 / tgt)) if tgt else 0
    filled = int(width * pct / 100) if tgt else 0
    remain = max(0, (tgt - val)) if tgt else 0
    if _HAS_RICH:
        from rich.text import Text as _T
        bar = _T()
        bar.append("│ ", style="#8E8E8E")
        bar.append("█" * filled, style="#5865F2")
        bar.append("░" * (width - filled), style="#8E8E8E")
        bar.append(f" {pct:3d}%  ", style="white")
        bar.append(f"{_fmt_mmss(val)}", style="white")
        bar.append(f" / {_fmt_mmss(tgt)}", style="#8E8E8E")
        bar.append(f"  ({remain}s lagi)", style="#8E8E8E")
        _console.print(bar, end="\r")
    else:
        g = _ANSI_GREEN if _USE_ANSI else ""
        d = _ANSI_GRAY if _USE_ANSI else ""
        x = _ANSI_OFF if _USE_ANSI else ""
        b = "█" * filled
        e = "░" * (width - filled)
        print(f"\r│ {g}{b}{d}{e}{x} {pct:3d}%  {val}/{tgt}  ({remain}s lagi)   ", end="", flush=True)

def _codex_tree_end(text: str) -> None:
    if _HAS_RICH:
        from rich.text import Text as _T

        t = _T()
        t.append("└ ", style="#8E8E8E")
        t.append("✓ ", style="#22C55E")
        t.append(text, style="white")
        _console.print(t)
        _console.print()
    else:
        print(f"└ ✓ {text}", flush=True)
        print("", flush=True)


def _codex_prompt(label: str) -> str:
    print(label, end="", flush=True)
    return input()


def clog(text: str, kind: str = "info") -> None:
    if kind == "err":
        _codex_line(text, "err")
    elif kind == "console":
        _codex_line(f"[Discord] {text}", "dim")
    elif kind == "status":
        _codex_status(text)
    elif kind == "current":
        _codex_line(text, "info")
    elif kind == "progress":
        if text:
            _codex_line(text, "dim")
    elif kind == "pass":
        _codex_line(text, "pass")
    else:
        _codex_line(text, "info")


class ConsoleApp:
    def __init__(self):
        self.cdp: CDPClient | None = None
        self.method: str = "legacy"
        self._phoenix_api = None
        self.stop_requested = threading.Event()
        self.worker: threading.Thread | None = None
        self._watcher_paused = threading.Event()

    def ask_method(self) -> str | None:
        _codex_line("Pilih metode:", "info")
        _codex_line("  1. Legacy  (CDP + inject JS, Discord Electron lama)", "info")
        _codex_line("  2. Phoenix (pure API, token dari LevelDB lokal)", "info")
        print("Pilihan [1/2, Enter=1]: ", end="", flush=True)
        try:
            ans = input().strip().lower()
        except (EOFError, KeyboardInterrupt):
            return None
        if ans in ("2", "phoenix", "p"):
            return "phoenix"
        return "legacy"

    def request_stop(self):
        if self.stop_requested.is_set():
            return
        self.stop_requested.set()
        _codex_status("Stopping... (JS: __discordQuestAuto.stop())")
        if self.cdp:
            threading.Thread(target=self._eval_stop, daemon=True).start()

    def _eval_stop(self):
        try:
            if self.cdp:
                self.cdp.eval_js("window.__discordQuestAuto && window.__discordQuestAuto.stop()", timeout=10)
        except Exception as e:
            _codex_line(f"eval stop gagal: {e}", "err")

    def ask_restart(self, port: int) -> bool:
        _codex_line("Discord sedang jalan tanpa --remote-debugging-port.", "info")
        _codex_line(f"Tutup Discord dan restart otomatis dengan CDP port {port}?", "info")
        _codex_line("Login tetap sama, tidak ada data yang hilang.", "dim")
        print("[Y]a / [N]o: ", end="", flush=True)
        try:
            ans = input().strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        return ans in ("y", "ya", "yes", "")

    def ask_scan_approval(self, items: list) -> list[str] | None:
        """
        Tampilkan daftar quest available (sudah urut orb desc dari JS).
        Return:
          - list[str] semua id kalau user acc semua / Enter kosong
          - list[str] subset kalau user ketik nomor (mis. "1,3")
          - [] kalau user ketik "n"/"no" (batal jalan, bukan error)
          - None kalau Ctrl+C / EOF
        """
        total_orbs = sum(int(i.get("orbs") or 0) for i in items)
        print("\nSCAN QUEST AVAILABLE", flush=True)
        _codex_line(f"{len(items)} quest | total orb: {total_orbs}", "info")
        if not items:
            _codex_line("(tidak ada quest available)", "dim")
            print("", flush=True)
            return []
        print("│ " + "-" * 78, flush=True)
        print(f"│ {'#':<3} {'Orb':>6}  {'Task':<22} {'Status':<10} {'Progress':<14} Quest", flush=True)
        print("│ " + "-" * 78, flush=True)
        for idx, it in enumerate(items, 1):
            done = int(it.get("secondsDone") or 0)
            need = int(it.get("secondsNeeded") or 0)
            prog = f"{done}/{need}s" if need else "-"
            orbs = int(it.get("orbs") or 0)
            name = str(it.get("questName") or "(tanpa nama)")
            task = str(it.get("taskName") or "-")
            status = "enrolled" if it.get("enrolled") else "baru"
            print(f"│ {idx:<3} {orbs:>6}  {task:<22} {status:<10} {prog:<14} {name}", flush=True)
        print("│ " + "-" * 78, flush=True)
        _codex_line("Urutan jalan: orb terbanyak dulu (sudah urut di atas).", "dim")
        print("", flush=True)
        _codex_line("Acc semua quest? Enter = YA semua. Ketik nomor buat subset, mis. 1,3,5. Ketik n = batal.", "info")
        print("Pilihan [Enter/y/n/nomor]: ", end="", flush=True)
        try:
            ans = input().strip().lower()
        except (EOFError, KeyboardInterrupt):
            return None
        if ans in ("", "y", "ya", "yes", "all", "semua"):
            return [str(i.get("id")) for i in items if i.get("id") is not None]
        if ans in ("n", "no", "tidak", "batal", "cancel"):
            return []
        picked: list[str] = []
        for tok in ans.replace(";", ",").split(","):
            tok = tok.strip()
            if not tok:
                continue
            if "-" in tok and tok.replace("-", "", 1).strip().isdigit():
                a, b = tok.split("-", 1)
                try:
                    lo, hi = int(a), int(b)
                except ValueError:
                    continue
                for n in range(min(lo, hi), max(lo, hi) + 1):
                    if 1 <= n <= len(items):
                        picked.append(str(items[n - 1].get("id")))
                continue
            if tok.isdigit():
                n = int(tok)
                if 1 <= n <= len(items):
                    picked.append(str(items[n - 1].get("id")))
        if picked:
            order = {str(i.get("id")): k for k, i in enumerate(items)}
            picked.sort(key=lambda x: order.get(x, 999))
            return picked
        _codex_line("Input tidak dikenali — anggap batal. Jalanin lagi kalau mau acc.", "err")
        return []

    def keyboard_watcher(self):
        while not self.stop_requested.is_set():
            if self._watcher_paused.is_set():
                time.sleep(0.15)
                continue
            try:
                if msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    if ch in ("s", "S"):
                        self.request_stop()
                        return
                    if ch == "\r":
                        # Enter juga stop, input() workflow tidak jalan saat ini.
                        self.request_stop()
                        return
                    if ch == "\x03":  # Ctrl+C char
                        self.request_stop()
                        return
            except Exception:
                return
            time.sleep(0.15)

    def run(self):
        def sigint_handler(signum, frame):
            self.request_stop()
            raise KeyboardInterrupt

        try:
            signal.signal(signal.SIGINT, sigint_handler)
        except Exception:
            pass

        _codex_header()
        print("", flush=True)
        _codex_line(f"JS: {get_js_path()}", "dim")
        _codex_line("Enter = mulai. Saat running: tekan S / Enter / Ctrl+C untuk stop.", "dim")
        print("", flush=True)

        try:
            _codex_prompt("Tekan Enter untuk START... ")
        except (EOFError, KeyboardInterrupt):
            _codex_tree_end("Batal.")
            return

        method = self.ask_method()
        if method is None:
            _codex_tree_end("Batal.")
            return
        self.method = method
        _codex_line(f"Metode: {'Phoenix (pure API)' if method == 'phoenix' else 'Legacy (CDP)'}", "dim")
        print("", flush=True)

        self.stop_requested.clear()
        watcher = threading.Thread(target=self.keyboard_watcher, daemon=True)
        watcher.start()

        try:
            if self.method == "phoenix":
                self._workflow_phoenix()
            else:
                self._workflow()
        except KeyboardInterrupt:
            self.request_stop()
            _codex_status("Dihentikan (Ctrl+C).")
        finally:
            if self.method == "legacy" and self.cdp:
                self.stop_requested.set()
                try:
                    self.cdp.eval_js("window.__discordQuestAuto && window.__discordQuestAuto.stop()", timeout=5)
                except Exception:
                    pass
                self.cdp.close()
            elif self.method == "phoenix":
                self.stop_requested.set()
                if self._phoenix_api:
                    try:
                        self._phoenix_api.close()
                    except Exception:
                        pass
            print("Tekan Enter untuk tutup...", end="", flush=True)
            try:
                input()
            except (EOFError, KeyboardInterrupt):
                pass

    def _workflow_phoenix(self):
        clog("Status: membaca token Phoenix + scan quest...", "status")
        try:
            token = _phoenix_get_leveldb_token()
        except Exception as e:
            clog(f"Gagal baca token LevelDB: {e}", "err")
            clog("Dibatalkan.", "status")
            return
        if not token:
            clog("Token tidak ditemukan di LevelDB.", "err")
            clog("Dibatalkan.", "status")
            return
        _codex_line("Token terbaca (tidak ditampilkan).", "dim")

        def stopped():
            return self.stop_requested.is_set()

        api = PhoenixQuestApi(token)
        self._phoenix_api = api
        try:
            me = api.me()
            _codex_line(f"Login sebagai {me.get('username')} ({me.get('id')})", "info")
            items = api.scan()
            _codex_line(f"Scan selesai: {len(items)} quest available (urut orb terbanyak dulu).", "info")

            self._watcher_paused.set()
            time.sleep(0.3)
            try:
                picked = self.ask_scan_approval(items)
            finally:
                self._watcher_paused.clear()
            if picked is None:
                clog("Acc dibatalkan (Ctrl+C).", "status")
                return
            if not picked:
                clog("Tidak ada quest yang di-acc. Selesai tanpa jalan.", "status")
                return

            raw_quests = {str(q.get("id")): q for q in api.list_quests()}
            picked_set = set(picked)
            chosen_items = [i for i in items if str(i.get("id")) in picked_set]
            clog(f"Start %d quest (urut orb terbanyak dulu):" % len(chosen_items), "status")
            for n, it in enumerate(chosen_items, 1):
                clog(f"  %d. [%s orb] %s" % (n, it.get("orbs"), it.get("questName")))

            results = []
            vocal_id = None
            vocal_checked = False
            for idx, item in enumerate(chosen_items, 1):
                if stopped():
                    break
                quest = raw_quests.get(str(item["id"]))
                if not quest:
                    results.append({**item, "result": "skipped", "claimed": False})
                    continue
                info = api.quest_info(quest)
                qname = info["questName"]
                _codex_line(f"Quest berjalan: ({idx}/{len(chosen_items)}) {qname} [{info['taskName']}] [{info['orbs']} orb]", "info")

                if not info["enrolled"]:
                    try:
                        api.ensure_enrolled(info["id"], stopped, quest)
                        quest = {**quest, "user_status": {**(quest.get("user_status") or {}), "enrolled_at": "auto"}}
                        info = api.quest_info(quest)
                    except Exception as e:
                        clog(f"Enroll {qname} gagal: {e}", "err")
                        results.append({**item, "result": "skipped", "claimed": False})
                        continue

                if not info["taskName"] or not info["secondsNeeded"]:
                    results.append({**item, "result": "skipped", "claimed": False})
                    continue

                def on_progress(v, tgt, _n=qname):
                    _codex_progress(_n, int(v), int(tgt or 0))

                ok = False
                try:
                    task = info["taskName"]
                    if task in ("WATCH_VIDEO", "WATCH_VIDEO_ON_MOBILE"):
                        ok = api.watch_video(info, stopped, on_progress)
                    elif task == "PLAY_ON_DESKTOP":
                        ok = api.play_desktop(info, stopped, on_progress)
                    elif task == "STREAM_ON_DESKTOP":
                        clog("Stream butuh Go Live beneran di VC + 1 orang lain. Heartbeat tetap dikirim.", "err")
                        ok = api.stream_desktop(info, stopped, on_progress)
                    elif task == "PLAY_ACTIVITY":
                        if not vocal_checked:
                            vocal_checked = True
                            _codex_status("Mencari voice channel untuk PLAY_ACTIVITY...")
                            vocal_id = api.vocal_channel_id()
                        if not vocal_id:
                            clog("Tidak ada voice channel/DM voice. PLAY_ACTIVITY dilewati.", "err")
                            ok = False
                        else:
                            ok = api.play_activity(info, vocal_id, stopped, on_progress)
                    elif task == "ACHIEVEMENT_IN_ACTIVITY":
                        _codex_status("Achievement: butuh OAuth grant ke app quest (discordsays). Grant baru dibuat lalu dicabut.")
                        if not vocal_checked:
                            vocal_checked = True
                            vocal_id = api.vocal_channel_id()
                        ok = api.achievement(info, vocal_id, stopped, on_progress)
                    else:
                        ok = False
                except PhoenixApiError as e:
                    clog(f"Quest {qname} gagal: HTTP {e.status} {e}", "err")
                    results.append({**item, "result": "failed", "claimed": False})
                    continue
                except Exception as e:
                    clog(f"Quest {qname} gagal: {e}", "err")
                    results.append({**item, "result": "failed", "claimed": False})
                    continue

                print("", flush=True)
                if stopped():
                    results.append({**item, "result": "skipped", "claimed": False})
                    break
                if ok:
                    claimed = False
                    try:
                        claimed = api.claim_reward(info["id"], info["config"], stopped, quest)
                    except Exception as e:
                        clog(f"Claim {qname} gagal: {e}", "err")
                    results.append({**item, "result": "completed", "claimed": bool(claimed)})
                    _codex_line(f"{qname} [{info['taskName']}] -> completed (orb: {info['orbs']})" + (" CLAIMED" if claimed else ""), "pass")
                else:
                    results.append({**item, "result": "skipped", "claimed": False})
                    _codex_line(f"{qname} [{info['taskName']}] -> dilewati", "dim")

            done_n = sum(1 for r in results if r.get("result") == "completed")
            skip_n = sum(1 for r in results if r.get("result") == "skipped")
            fail_n = sum(1 for r in results if r.get("result") == "failed")
            claimed_n = sum(1 for r in results if r.get("claimed"))
            orbs_done = sum(int(r.get("orbs") or 0) for r in results if r.get("result") == "completed" and r.get("claimed"))
            _codex_tree_end(f"Done. {done_n} selesai, {skip_n} dilewati, {fail_n} gagal, {claimed_n} claimed. Orb claimed: {orbs_done}.")
        except PhoenixApiError as e:
            clog(f"Phoenix API gagal: HTTP {e.status} {e}", "err")
            if e.status == 401:
                clog("Token ditolak (401). Login ulang di Discord Phoenix lalu coba lagi.", "err")
        except Exception as e:
            clog(f"Phoenix workflow gagal: {e}", "err")

    def _workflow(self):
        port = CONFIG["cdp_port"]
        host = CONFIG["cdp_host"]

        clog("Status: mencari Discord.exe...", "status")

        js_path = get_js_path()
        if not os.path.exists(js_path):
            clog(f"File JS tidak ditemukan: {js_path}", "err")
            clog("Taruh discord_orbs.js di folder yang sama dengan .py ini, atau set env DISCORD_ORBS_JS.", "err")
            clog("Dibatalkan.", "status")
            return
        js_code = open(js_path, "r", encoding="utf-8").read()
        clog(f"JS dimuat: {js_path} ({len(js_code)} chars)")

        exe = find_discord_exe()
        if not exe:
            clog("Discord.exe (Legacy) tidak ditemukan. Install Discord Electron lama, atau isi CONFIG['discord_exe'] manual.", "err")
            clog("Dibatalkan.", "status")
            return

        already_debug = False
        try:
            t = cdp_targets(port, host)
            already_debug = bool(t and t.get("webSocketDebuggerUrl"))
        except Exception:
            already_debug = False

        if already_debug:
            clog("CDP sudah aktif di port %d. Discord tidak akan direstart." % port)
        elif discord_is_running():
            clog("Discord sedang jalan tanpa remote debugging. Harus direstart dulu.", "err")
            if not self.ask_restart(port):
                clog("Restart dibatalkan. Tutup Discord manual lalu jalanin script ini lagi.", "status")
                return
            clog("Menutup Discord lama...")
            if not kill_discord():
                clog("Gagal menutup semua proses Discord.exe. Tutup manual lalu coba lagi.", "err")
                clog("Dibatalkan.", "status")
                return
            clog("Discord lama tertutup. Menyalakan dengan CDP...")
            launch_discord_with_cdp(exe, port)
        else:
            clog("Discord tidak jalan. Menyalakan dengan CDP...")
            launch_discord_with_cdp(exe, port)

        clog(f"Menunggu CDP di http://{host}:{port}/json/list ...", "status")
        target = wait_for_cdp(port, host, CONFIG["restart_wait_s"], lambda m, k="err": clog(m, k))
        if not target:
            clog("CDP gagal siap. Discord versi baru mungkin memblokir flag ini, atau port bentrok.", "err")
            clog("Dibatalkan.", "status")
            return
        ws_url = target["webSocketDebuggerUrl"]
        clog(f"Target: {target.get('url')}")

        self.cdp = CDPClient(ws_url)
        self.cdp.on_console = lambda txt: clog(txt, "console")
        self.cdp.call("Runtime.enable")
        self.cdp.call("Page.enable")
        clog("Terhubung ke CDP. Menginject JS...")

        for _ in range(30):
            if self.stop_requested.is_set():
                raise RuntimeError("stop")
            try:
                ready = self.cdp.eval_js("typeof webpackChunkdiscord_app !== 'undefined'", timeout=10)
            except Exception:
                ready = False
            if ready:
                break
            time.sleep(1)
        else:
            clog("webpackChunkdiscord_app tidak muncul. Tunggu Discord selesai load, lalu jalanin lagi.", "err")
            return

        self.cdp.eval_js("window.__discordQuestAutoArm = true", timeout=10)
        self.cdp.eval_js(js_code, timeout=15)
        clog("JS diinject. Scan quest...", "status")

        # Jangan auto-start dari inject.
        scan = None
        for _ in range(30):
            if self.stop_requested.is_set():
                raise RuntimeError("stop")
            try:
                scan = self.cdp.eval_js(
                    "(() => { const a = window.__discordQuestAuto; if (!a) return null;"
                    " const s = a.scan ? a.scan() : (a.status ? a.status.scan : null); return s; })()",
                    timeout=10,
                )
            except Exception:
                scan = None
            if scan and isinstance(scan.get("items"), list):
                break
            if self.stop_requested.wait(1):
                raise RuntimeError("stop")
        if not scan or not isinstance(scan.get("items"), list):
            clog("Scan gagal: __discordQuestAuto.scan tidak mengembalikan daftar. JS mungkin versi lama / store belum siap.", "err")
            clog("Dibatalkan.", "status")
            return

        items = scan.get("items") or []
        items_sorted = sorted(
            items,
            key=lambda i: (-(int(i.get("orbs") or 0)), str(i.get("questName") or "")),
        )
        clog(f"Scan selesai: {len(items_sorted)} quest available (urut orb terbanyak dulu).", "status")

        # Pause watcher supaya Enter acc tidak ke-detect stop.
        self._watcher_paused.set()
        time.sleep(0.3)
        try:
            picked = self.ask_scan_approval(items_sorted)
        finally:
            self._watcher_paused.clear()
        if picked is None:
            clog("Acc dibatalkan (Ctrl+C).", "status")
            return
        if not picked:
            clog("Tidak ada quest yang di-acc. Selesai tanpa jalan.", "status")
            return

        picked_set = set(picked)
        chosen = [i for i in items_sorted if str(i.get("id")) in picked_set]
        clog(f"Start %d quest (urut orb terbanyak dulu):" % len(chosen), "status")
        for n, it in enumerate(chosen, 1):
            clog(f"  %d. [%s orb] %s" % (n, it.get("orbs"), it.get("questName")))

        started = self.cdp.eval_js(
            "window.__discordQuestAuto.start(%s)" % json.dumps(picked),
            timeout=10,
        )
        if not started:
            clog("JS menolak start (masih running?). Stop dulu lalu coba lagi.", "err")
            return
        clog("JS diinject + quest mulai. Tekan S / Enter / Ctrl+C untuk stop.", "status")

        last_n = -1
        last_cur_key = None
        while not self.stop_requested.is_set():
            try:
                st = self.cdp.eval_js(
                    "(() => { const a = window.__discordQuestAuto;"
                    " if (!a) return {missing:true};"
                    " const s = a.status;"
                    " return {missing:false, running:s.running, stopped:s.stopped,"
                    " current:s.current, results:s.results, queue:s.queue, done:s.done, error:s.error}; })()",
                    timeout=10,
                )
            except Exception as e:
                clog(f"Poll status gagal: {e}", "err")
                if self.stop_requested.wait(2):
                    break
                continue

            if not st or st.get("missing"):
                if self.stop_requested.wait(1):
                    break
                continue

            cur = st.get("current")
            queue_list = st.get("queue") or []
            if cur:
                key = (cur.get("quest"), cur.get("task"), cur.get("orbs"))
                if key != last_cur_key:
                    last_cur_key = key
                    idx_txt = ""
                    if queue_list:
                        for qi, q in enumerate(queue_list, 1):
                            if q.get("questName") == cur.get("quest"):
                                idx_txt = f" ({qi}/{len(queue_list)})"
                                break
                    orb_txt = f" [{cur.get('orbs')} orb]" if cur.get("orbs") is not None else ""
                    clog(f"Quest berjalan:{idx_txt} {cur.get('quest')} [{cur.get('task')}]{orb_txt}", "current")
                val, tgt = cur.get("value"), cur.get("target")
                if val is not None and tgt:
                    _codex_progress(cur.get("quest") or "", int(val), int(tgt))
            else:
                if last_cur_key is not None:
                    last_cur_key = None
                    clog("Quest berjalan: —", "current")

            if st.get("error"):
                clog(f"Error JS terakhir: {st['error']}", "err")

            results = st.get("results") or []
            if len(results) != last_n:
                if last_n >= 0:
                    for r in results[last_n:]:
                        _codex_line(f"{r.get('quest')} [{r.get('task')}] -> {r.get('result')} (orb: {r.get('orbs')})" + (" CLAIMED" if r.get("claimed") else ""), "pass" if r.get("result") == "completed" else ("err" if r.get("result") == "failed" else "dim"))
                last_n = len(results)

            if st.get("done") and not st.get("running"):
                done_n = sum(1 for r in results if r.get("result") == "completed")
                skip_n = sum(1 for r in results if r.get("result") == "skipped")
                fail_n = sum(1 for r in results if r.get("result") == "failed")
                orbs_done = sum(int(r.get("orbs") or 0) for r in results if r.get("result") == "completed" and r.get("claimed"))
                claimed_n = sum(1 for r in results if r.get("claimed"))
                print(flush=True)
                _codex_tree_end(f"Done. {done_n} selesai, {skip_n} dilewati, {fail_n} gagal, {claimed_n} claimed. Orb claimed: {orbs_done}.")
                break

            if self.stop_requested.wait(CONFIG["poll_interval_s"]):
                break

        if self.stop_requested.is_set():
            clog("Workflow dihentikan user.", "status")


def main():
    app = ConsoleApp()
    app.run()


if __name__ == "__main__":
    main()
