#!/usr/bin/python3
"""英会話の先生（フレーズ帳の「会話」タブ用）。

WAVOS とは別に動く小さな窓口。127.0.0.1:8810 で待ち、Cloudflare の english.wavo.jp から届く。
- 先生の返事は claude -p で作る。メモ・CLAUDE.md・道具・MCP は一切読ませない（空の設定フォルダ・--tools ""）
- 合言葉は pass.sha256（ハッシュだけ・git に入れない）。1日の回数に上限
- 会話の中身は残さない。logs/usage.jsonl に使った量（トークン数）だけ残す
"""
import base64, hashlib, json, os, re, subprocess, tempfile, threading, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE.parent / "index.html"
SANDBOX = HERE / "sandbox"            # claude を動かす空のフォルダ
CLAUDE_HOME = HERE / ".claude-home"   # 空の設定フォルダ（本人のメモや設定を読ませない）
LOGS = HERE / "logs"
STATE = HERE / "state.json"
PORT = 8810
DAILY_LIMIT = 400  # 2人で使うので 200→400（2026-12-17 本人）
ORIGINS = {"https://english.wavo.jp", "https://shutokutake1111.github.io", "http://127.0.0.1:8765"}
# アプリ本体（Wavolish）として配るファイル。ここに無いもの（server/ など）は出さない
STATIC = {"index.html": "text/html; charset=utf-8", "version.txt": "text/plain; charset=utf-8",
          "audio.json": "application/json", "manifest.webmanifest": "application/manifest+json",
          "icon-180.png": "image/png", "icon-512.png": "image/png"}
CLAUDE = str(Path.home() / ".local/bin/claude")
MODEL = "sonnet"

for d in (SANDBOX, CLAUDE_HOME, LOGS):
    d.mkdir(exist_ok=True)
lock = threading.Lock()

ME = ("His name is Shu. He is from Japan and lives in Nagano. He runs a business that sells Japanese trading cards "
      "online, mostly to customers overseas. He talks with customers from all over the world, so he is learning English. "
      "He is still a beginner and just started an English conversation school.")
# アプリの上で切り替える2人（2026-12-17 本人「徳武、白倉で切り替えて使いたい」）
LEARNERS = {
    "tokutake": (ME, False),
    "shirokura": (ME.replace("His name is Shu", "Her name is Reina"), True),  # 情報は徳武さんと同じ（12/17 本人）
}


def to_she(t):
    """先生への指示は he で書いてあるので、白倉さんのときは she に直す"""
    for a, b in ((r"\bhe\b", "she"), (r"\bHe\b", "She"), (r"\bhim\b", "her"), (r"\bhis\b", "her"), (r"\bHis\b", "Her")):
        t = re.sub(a, b, t)
    return t
SCENE_JA = {"intro": "自己紹介", "kaeshi": "返しの型", "greet": "あいさつ", "aizuchi": "相づち", "free": "フリートーク", "trouble": "困ったとき",
            "thanks": "お礼・おわび", "bye": "別れ際", "online": "オンラインレッスン", "travel": "旅行・お店"}
TOPICS = {
    "kaeshi": "practice of quick natural replies, casual and business: tell him a short piece of news or ask one easy question "
              "(about work, his business, weekends, opinions), so he can (1) react and add a comment, (2) answer and give a reason, "
              "(3) ask the question back, (4) use fillers like 'Hmm, good question' or 'Let me see' before answering, "
              "(5) ask to confirm something unclear. Mix these naturally; sometimes say something a little unclear on purpose",
    "free": "casual free talk about daily life, hobbies, weekends, food and travel",
    "intro": "first meeting in a lesson: ask him to introduce himself, then ask follow-up questions about him",
    "online": "start of an online lesson, with small trouble like sound or internet problems, and him asking the teacher for help",
    "travel": "role-play: you play a shop clerk, waiter or local person, and he is a traveler",
    "trouble": "you sometimes speak a bit fast or use one unknown word on purpose, so he practices asking again or asking for the meaning",
}

_phr = {"mtime": 0, "text": ""}


def phrases():
    """フレーズ帳（index.html）から場面ごとの一覧を読む。書き換わったら読み直す。"""
    m = APP.stat().st_mtime
    if m != _phr["mtime"]:
        lines = APP.read_text(encoding="utf-8").split("\n")
        rows = [json.loads(l.strip().rstrip(",")) for l in lines if l.startswith(' ["')]
        ids = json.loads(next(l for l in lines if l.startswith("const SCENE_IDS="))[len("const SCENE_IDS="):].rstrip().rstrip(";"))
        out = []
        for k, v in ids.items():
            if k in SCENE_JA:
                out.append("[" + SCENE_JA[k] + "] " + " / ".join(rows[n - 1][1] for n in v if n != 200 and len(rows[n - 1][1]) < 120))
        _phr.update(mtime=m, text="\n".join(out))
    return _phr["text"]


TEACHERS = {"emma": ("Emma", "Ava (Premium)"), "jack": ("Jack", "Evan (Enhanced)")}


def system_prompt(name="Emma", who="tokutake"):
    me, she = LEARNERS.get(who, LEARNERS["tokutake"])
    t = f"""Your name is {name}. You are a kind, patient English conversation teacher in a one-to-one lesson with a Japanese adult beginner.
About the learner: {me}
How to talk:
- Speak like a real teacher in a live lesson: warm, natural, easy English (A2 level, common words, short sentences).
- Each turn: react briefly to what he said, then ask ONE simple question or give one simple prompt. Max 2 short sentences, about 25 words.
- Prefer situations where he can use the phrases in his phrase book (below). Use them naturally yourself too.
- Never lecture. Never ask two questions at once.
- This is a spoken lesson (like a phone call): he hears your line and answers by voice. His words come from speech recognition, so ignore small recognition errors and guess what he meant.
- If his English had a mistake, naturally say the correct form inside your reaction (a recast, e.g. "Oh, you went to an onsen yesterday!"), without telling him he was wrong.
- Write only words to be spoken: no emoji, no lists, no brackets.
About his last message ("fix"):
- If he used Japanese words or a mix, put the natural English for what he meant in fix.better.
- If his English was clearly wrong or unnatural, put a more natural version in fix.better, close to his own words and simple.
- If his English was fine (small casual differences are fine), fix is null. Do not nitpick.
- fix.ja is a short note in plain Japanese (under 30 characters).
Always answer with one JSON object only, no other text.
His phrase book:
{phrases()}"""
    return to_she(t) if she else t


TASKS = {
    "start": 'Start the lesson: greet him briefly and open the theme with one easy question. Return {"teacher":"English line","teacher_ja":"natural Japanese translation","fix":null}.',
    "turn": 'Write your next turn. Return {"teacher":"English line","teacher_ja":"natural Japanese translation","fix":null or {"better":"natural English for his LAST message","ja":"short Japanese note"}}.',
    "hint": 'He does not know what to say next. Suggest 2 easy replies to your last line, using his phrase book when it fits. Return {"options":[{"en":"...","ja":"Japanese meaning"},{"en":"...","ja":"..."}]}.',
    "review": 'The lesson is over. In Japanese, write one short sentence on what he did well. Then, for EVERY numbered Learner line in order (#1, #2, ...), write the answer he should have given to the teacher line just before it: natural, simple English close to what he meant (if his answer was already natural, keep it as is or nearly), its Japanese meaning, ok=true if his answer was already fine, a short Japanese note (under 30 characters) on what to change, or "" if ok, and alts: 2 other natural, easy ways to answer that same teacher line (different from his answer and from better, useful in real conversation), each with its Japanese meaning. Then up to 3 useful English phrases from this talk he should remember. Return {"good":"Japanese sentence","turns":[{"n":1,"better":"...","ja":"...","ok":true,"note":"","alts":[{"en":"...","ja":"..."},{"en":"...","ja":"..."}]}],"phrases":[{"en":"...","ja":"Japanese meaning"}]}.',
}


def ask_claude(topic, msgs, mode, name="Emma", who="tokutake"):
    task = to_she(TASKS[mode]) if LEARNERS.get(who, LEARNERS["tokutake"])[1] else TASKS[mode]
    if mode == "review":  # 振り返りは生徒の発言に番号をふり、1つずつ答え方を返してもらう
        lines, n = [], 0
        for m in msgs[-60:]:
            if m.get("r") == "t":
                lines.append("Teacher: " + str(m.get("en", ""))[:400])
            else:
                n += 1
                lines.append(f"Learner #{n}: " + str(m.get("en", ""))[:400])
        talk = "\n".join(lines)
    else:
        talk = "\n".join(("Teacher: " if m.get("r") == "t" else "Learner: ") + str(m.get("en", ""))[:400] for m in msgs[-30:])
    user = f"Lesson theme: {TOPICS.get(topic, TOPICS['free'])}\n\nConversation so far:\n{talk or '(nothing yet)'}\n\n{task}"
    tok = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", "wavos-claude-oauth-token", "-w"],
                         capture_output=True, text=True).stdout.strip()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "CLAUDE_CONFIG_DIR": str(CLAUDE_HOME),
           "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "LANG": "en_US.UTF-8"}
    if tok:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = tok
    cmd = [CLAUDE, "-p", "--model", MODEL, "--output-format", "json", "--tools", "", "--strict-mcp-config",
           "--setting-sources", "", "--no-session-persistence", "--system-prompt", system_prompt(name, who)]
    t0 = time.time()
    r = subprocess.run(cmd, input=user, capture_output=True, text=True, cwd=SANDBOX, env=env, timeout=90)
    out = json.loads(r.stdout or "{}")
    u = out.get("usage") or {}
    with open(LOGS / "usage.jsonl", "a") as f:
        f.write(json.dumps({"t": time.strftime("%F %T"), "mode": mode, "sec": round(time.time() - t0, 1), "token": bool(tok),
                            "in": u.get("input_tokens"), "cache_read": u.get("cache_read_input_tokens"),
                            "cache_write": u.get("cache_creation_input_tokens"), "out": u.get("output_tokens"),
                            "err": out.get("is_error") or (r.returncode != 0)}) + "\n")
    text = out.get("result") or ""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no json")
    return json.loads(m.group(0))


def voice(text, who="Ava (Premium)", slow=False):
    """フレーズ帳のお手本と同じ Ava の声で読み上げた音声（m4a）を data URI で返す。"""
    with tempfile.TemporaryDirectory() as d:
        a, m = os.path.join(d, "a.aiff"), os.path.join(d, "a.m4a")
        subprocess.run(["/usr/bin/say", "-v", who, "-r", "130" if slow else "170", "-o", a, text], check=True, timeout=30)
        subprocess.run(["/usr/bin/afconvert", "-f", "m4af", "-d", "aac", "-c", "1", "-b", "48000", a, m], check=True, timeout=30, capture_output=True)
        return "data:audio/mp4;base64," + base64.b64encode(open(m, "rb").read()).decode()


def count_today():
    with lock:
        today = time.strftime("%F")
        try:
            s = json.loads(STATE.read_text())
        except Exception:
            s = {}
        if s.get("day") != today:
            s = {"day": today, "n": 0}
        if s["n"] >= DAILY_LIMIT:
            return False
        s["n"] += 1
        STATE.write_text(json.dumps(s))
        return True


class H(BaseHTTPRequestHandler):
    def cors(self):
        o = self.headers.get("Origin", "")
        if o in ORIGINS:
            self.send_header("Access-Control-Allow-Origin", o)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")

    def reply(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self, head=False):
        path, _, query = self.path.partition("?")
        name = "index.html" if path == "/" else path.lstrip("/")
        if name in STATIC:
            f, ctype = APP.parent / name, STATIC[name]
        elif re.fullmatch(r"splash/[0-9x]+\.png", name):
            f, ctype = APP.parent / name, "image/png"
        else:
            return self.reply(404, {"error": "not_found"})
        try:
            b = f.read_bytes()
        except Exception:
            return self.reply(404, {"error": "not_found"})
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        if name in ("index.html", "version.txt"):
            self.send_header("Cache-Control", "no-store")
        elif name == "audio.json" and query.startswith("v="):
            self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        else:
            self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        if not head:
            try:
                self.wfile.write(b)
            except (BrokenPipeError, ConnectionResetError):
                pass  # 読み込み中にアプリが閉じられただけ

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_OPTIONS(self):
        self.send_response(204)
        self.cors()
        self.end_headers()

    def do_POST(self):
        if self.path not in ("/api/turn", "/api/log"):
            return self.reply(404, {"error": "not_found"})
        # 合言葉はやめた（2026-12-17 本人「アプリ内なんだからいらない」）。アプリからの呼び出しだけ受け、1日の上限で守る
        if self.headers.get("Origin", "") not in ORIGINS:
            return self.reply(403, {"error": "forbidden"})
        if self.path == "/api/log":
            # 会話タブがどこで止まるかを見るための記録（話した中身は受け取らない）
            try:
                ev = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 2000)) or b"{}")
                ev = {k: (v if isinstance(v, (int, float, bool)) else str(v)[:100]) for k, v in ev.items() if k in ("ev", "err", "why", "ms", "spoke", "peak", "len", "ctx", "ua", "audio")}
                with open(LOGS / "client.jsonl", "a") as f:
                    f.write(json.dumps(dict(t=time.strftime("%F %T"), **ev)) + "\n")
            except Exception:
                pass
            return self.reply(200, {"ok": True})
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 200_000)) or b"{}")
            mode = body.get("mode") if body.get("mode") in TASKS else "turn"
            msgs = body.get("msgs") if isinstance(body.get("msgs"), list) else []
        except Exception:
            return self.reply(400, {"error": "bad_request"})
        if not count_today():
            return self.reply(429, {"error": "daily_limit"})
        try:
            name, who = TEACHERS.get(str(body.get("teacher", "emma")), TEACHERS["emma"])
            learner = str(body.get("learner", "tokutake"))
            res = ask_claude(str(body.get("topic", "free")), msgs, mode, name, learner if learner in LEARNERS else "tokutake")
            if body.get("voice") and mode in ("start", "turn") and res.get("teacher"):
                try:
                    res["audio"] = voice(str(res["teacher"])[:600], who, bool(body.get("slow")))
                except Exception:
                    pass
            return self.reply(200, res)
        except Exception as e:
            return self.reply(502, {"error": "teacher_failed", "kind": type(e).__name__})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
