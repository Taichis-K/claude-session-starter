#!/usr/bin/env python3
"""claude-session-starter (css)

このマシンで常駐させる Claude Code セッションを台帳で管理し、
1 セッション = 1 ターミナルウィンドウで起動・停止・一括再起動する。

  css list [--group G]           台帳と稼働状態の一覧（--group でそのグループだけ）
  css add <name> <cwd> [--start] 新しいセッションを台帳に登録
  css adopt <name> [--move]      いま動いているセッションを台帳に取り込む（--move ですぐウィンドウへ移す）
  css start <name>|--group G     起動（会話があれば --resume で引き継ぐ）
  css ensure <name>|--group G    動いていればそのまま（running）、止まっていれば起動して返す
  css stop <name>|--group G [--force]  idle になるのを待って停止
  css restart <name> [--detach] [--notify <名前>]
                                 停止して起動し直す（自分自身なら --detach。--notify で完了を知らせさせる）
  css remove <name> [--force]    停止して台帳から削除（会話自体は消さない）
  css set <name> [--[no-]autostart] [--arg=...]... [--clear-args] [--desktop <名前|番号>] [--clear-desktop]
                                 復元対象の切り替え・claude への追加引数・起動先の仮想デスクトップ（Windows）の変更
                                 [--group G]... [--ungroup G]... [--clear-groups]  グループへの出し入れ
  css history <name>             これまでの会話（/clear などで切り替わる前の sessionId）の一覧
  css back <name> [<sessionId>]  以前の会話に戻す（省略時は 1 つ前。動いていれば止めて起動し直す）
  css desktops                   仮想デスクトップの一覧（Windows）
  css restore [--update] [--delay <秒>]
                                 autostart のうち止まっているものを全部起動
  css restart-all [--no-update]  全部閉じる → claude update → 全部復活

すべてのコマンドは --json で機械可読な出力になる（制御用 Claude 向け）。
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

HOME = Path.home()
DATA_DIR = Path(os.environ.get("CSS_HOME", HOME / ".claude-session-starter"))
REGISTRY = DATA_DIR / "sessions.json"
LOG_DIR = DATA_DIR / "logs"
APP_DIR = Path(__file__).resolve().parent
IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

# 起動元（VS Code 拡張や別の claude）から子に漏らしてはいけない環境変数
SCRUB_PREFIXES = ("CLAUDE", "VSCODE_", "ELECTRON_")
SCRUB_NAMES = {"NO_COLOR", "FORCE_COLOR"}

HOOK_CMD = "_session-start"  # SessionStart フックから呼ばれる内部コマンド


class CssError(Exception):
    pass


# ---------------------------------------------------------------- 台帳

HISTORY_MAX = 20  # 1 セッションにつき控えておく以前の会話の数


def _retry_io(fn):
    """Windows では、別のプロセスが読み書きしている瞬間に PermissionError になることがあるので少し待ってやり直す。"""
    for _ in range(50):
        try:
            return fn()
        except PermissionError:
            time.sleep(0.02)
    return fn()


def load_registry() -> list[dict]:
    if not REGISTRY.exists():
        return []
    return json.loads(_retry_io(lambda: REGISTRY.read_text(encoding="utf-8")))


def save_registry(entries: list[dict]) -> None:
    """edit_registry の中からだけ呼ぶ（ロックなしで書くと、同時に動いた別の書き込みを消してしまう）。"""
    tmp = REGISTRY.with_suffix(".tmp")
    tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    _retry_io(lambda: tmp.replace(REGISTRY))


@contextlib.contextmanager
def registry_lock(timeout: float = 10):
    """台帳の読み書きを 1 プロセスずつにする。プロセスが落ちればロックは OS が外す。入れ子にはできない。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(DATA_DIR / "sessions.lock", "a+b") as f:
        def lock(on: bool) -> None:
            if IS_WIN:
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK if on else msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB if on else fcntl.LOCK_UN)
        end = time.monotonic() + timeout
        while True:
            try:
                lock(True)
                break
            except OSError:
                if time.monotonic() > end:
                    raise CssError("台帳を別の処理が使用中です。少し待ってからやり直してください")
                time.sleep(0.05)
        try:
            yield
        finally:
            lock(False)


@contextlib.contextmanager
def edit_registry():
    """台帳をロックして読み、with の中で変更された内容を書き戻す。例外が出たら書かない。"""
    with registry_lock():
        entries = load_registry()
        before = json.dumps(entries)
        yield entries
        if json.dumps(entries) != before:
            save_registry(entries)


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def switch_session(e: dict, new: str, reason: str) -> None:
    """台帳の 1 件を新しい sessionId に切り替え、それまでの ID を履歴に残す（edit_registry の中で呼ぶ）。"""
    old = e["sessionId"]
    if old == new:
        return
    hist = [h for h in e.get("history", []) if h["sessionId"] not in (old, new)]
    hist.append({"sessionId": old, "until": now_iso(), "reason": reason})
    e["history"] = hist[-HISTORY_MAX:]
    e["sessionId"] = new
    # mac: ウィンドウ ID の控えは sessionId 名なので付け替える（しないと stop で古いウィンドウが閉じない）
    src = DATA_DIR / "windows" / old
    if src.exists():
        src.replace(DATA_DIR / "windows" / new)


def public(e: dict) -> dict:
    """表示用。履歴は長くなるので `history` コマンドでだけ見せる。"""
    return {k: v for k, v in e.items() if k != "history"}


def find_entry(entries: list[dict], name: str) -> dict:
    for e in entries:
        if e["name"] == name:
            return e
    raise CssError(f"台帳に '{name}' がありません")


# ---------------------------------------------------------------- claude

def claude_bin() -> str:
    path = shutil.which("claude")
    if not path:
        raise CssError("claude コマンドが見つかりません")
    return path


def clean_env() -> dict:
    return {k: v for k, v in os.environ.items()
            if not k.startswith(SCRUB_PREFIXES) and k not in SCRUB_NAMES}


def live_sessions() -> dict[str, dict]:
    """claude agents --json の結果を sessionId をキーにして返す。"""
    before = {e["name"]: e["sessionId"] for e in load_registry()}
    out = subprocess.run([claude_bin(), "agents", "--json"], capture_output=True, stdin=subprocess.DEVNULL,
                         text=True, encoding="utf-8", env=clean_env(), timeout=60)
    if out.returncode != 0:
        raise CssError(f"claude agents に失敗: {out.stderr.strip()}")
    # 終了直後のセッションがしばらく一覧に残るので、プロセスが消えたものは除く
    live = {s["sessionId"]: s for s in json.loads(out.stdout or "[]")
            if s.get("pid") and pid_alive(s["pid"])}
    follow_session_changes(live, before)
    return live


def _same_dir(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def _changed_recently(e: dict, seconds: float = 60) -> bool:
    hist = e.get("history")
    if not hist:
        return False
    age = dt.datetime.now().astimezone() - dt.datetime.fromisoformat(hist[-1]["until"])
    return 0 <= age.total_seconds() < seconds


def follow_session_changes(live: dict[str, dict], before: dict[str, str]) -> None:
    """フックが付いていないセッション（css 以外で起動して adopt しただけのものなど）のための補助。

    /clear などで会話が切り替わると、同じプロセスのまま sessionId が変わる。
    台帳の sessionId が動いていないとき、同じ名前・同じフォルダで動いているセッションが 1 つだけあれば、
    それを同じセッションとみなして台帳の sessionId を書き換える（以後の停止・再起動は新しい会話を扱う）。

    live は取得に数秒かかり古いことがあるので、取得の前（before）から台帳が変わったものと、
    変わったばかりのものは触らない（フックが書いた新しい ID を古い ID に戻してしまうため）。"""
    if all(sid in live for sid in before.values()):
        return
    with edit_registry() as entries:
        claimed = {e["sessionId"] for e in entries}
        for e in entries:
            if e["sessionId"] in live or before.get(e["name"]) != e["sessionId"] or _changed_recently(e):
                continue
            cands = [s for s in live.values()
                     if s.get("name") == e["name"] and _same_dir(s.get("cwd", ""), e["cwd"])
                     and s["sessionId"] not in claimed]
            if len(cands) == 1:
                claimed.discard(e["sessionId"])
                switch_session(e, cands[0]["sessionId"], "follow")
                claimed.add(e["sessionId"])


# ---------------------------------------------------------------- SessionStart フック

def hook_settings(entry: dict) -> tuple[Path | None, list[str]]:
    """会話が切り替わるたびに css へ知らせる SessionStart フックの設定ファイルを作る。

    (設定ファイル, claude に渡す追加引数) を返す。追加引数に --settings があれば、その内容に足し合わせる
    （--settings を 2 つ渡すと片方しか効かないため）。読めないときはフックを付けず、引数もそのまま返す。"""
    rest, given = [], None
    it = iter(entry.get("args", []))
    for a in it:
        if a == "--settings":
            given = next(it, "")
        elif a.startswith("--settings="):
            given = a.split("=", 1)[1]
        else:
            rest.append(a)
    settings: dict = {}
    try:
        if given is not None:
            text = given if given.lstrip().startswith("{") else \
                (Path(entry["cwd"]) / Path(given).expanduser()).read_text(encoding="utf-8-sig")
            settings = json.loads(text)
        py = Path(sys.executable)
        if py.name.lower() == "pythonw.exe" and py.with_name("python.exe").exists():
            py = py.with_name("python.exe")
        settings.setdefault("hooks", {}).setdefault("SessionStart", []).append({"hooks": [{
            "type": "command", "command": str(py), "timeout": 15,
            "args": [str(Path(__file__).resolve()), HOOK_CMD, str(DATA_DIR.resolve()), entry["id"]]}]})
    except (OSError, ValueError, AttributeError):
        return None, list(entry.get("args", []))
    d = DATA_DIR / "hooks"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{entry['id']}.json"
    f.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    return f, rest


def on_session_start(home: str, entry_id: str) -> int:
    """フックの本体。標準出力は会話に入ってしまうので何も出さず、失敗してもセッションの邪魔をしない。"""
    global DATA_DIR, REGISTRY, LOG_DIR
    DATA_DIR = Path(home)
    REGISTRY, LOG_DIR = DATA_DIR / "sessions.json", DATA_DIR / "logs"
    msg = None
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        new, source = str(uuid.UUID(data["session_id"])), str(data.get("source", ""))
        with edit_registry() as entries:
            e = next((e for e in entries if e.get("id") == entry_id), None)
            if e and e["sessionId"] != new:
                other = next((o["name"] for o in entries if o["sessionId"] == new), None)
                if other:
                    msg = f"{e['name']}: {new} は '{other}' の会話なので台帳を変えない（{source}）"
                else:
                    msg = f"{e['name']}: {e['sessionId']} -> {new}（{source}）"
                    switch_session(e, new, source)
    except Exception as ex:  # noqa: BLE001
        msg = f"失敗 id={entry_id}: {type(ex).__name__}: {ex}"
    if msg:
        with contextlib.suppress(OSError):
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            with open(LOG_DIR / "session-start.log", "a", encoding="utf-8") as f:
                f.write(f"[{now_iso()}] {msg}\n")
    return 0


def refresh(entry: dict) -> dict:
    """台帳から最新の内容を読み直す（follow_session_changes で sessionId が変わっていることがある）。"""
    for e in load_registry():
        if e["name"] == entry["name"]:
            return e
    return entry


def has_transcript(session_id: str) -> bool:
    projects = HOME / ".claude" / "projects"
    return any(projects.glob(f"*/{session_id}.jsonl"))


# ---------------------------------------------------------------- ウィンドウ

def mac_window_file(session_id: str) -> Path:
    d = DATA_DIR / "windows"
    d.mkdir(parents=True, exist_ok=True)
    return d / session_id


def close_mac_window(session_id: str) -> None:
    """mac: stop したセッションの Terminal ウィンドウを閉じる（プロセス終了済みなら確認なしで閉じる）。"""
    f = mac_window_file(session_id)
    if not IS_MAC or not f.exists():
        return
    wid = f.read_text(encoding="utf-8").strip()
    f.unlink()
    if wid.isdigit():
        subprocess.run(["osascript", "-e",
                        f'tell application "Terminal" to close (every window whose id is {wid})'],
                       capture_output=True, stdin=subprocess.DEVNULL, env=clean_env())


def terminal_windows() -> dict[int, str]:
    """Windows: Windows Terminal のトップレベルウィンドウ {hwnd: タイトル}。"""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    found: dict[int, str] = {}
    proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _):
        cls = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls, 256)
        if cls.value == "CASCADIA_HOSTING_WINDOW_CLASS":
            title = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, title, 512)
            found[int(hwnd)] = title.value
        return True

    user32.EnumWindows(proc_t(cb), 0)
    return found


def move_to_desktop(entry: dict, before: dict[int, str], timeout: float = 20) -> str:
    """Windows: 起動後に新しく現れた Windows Terminal のウィンドウを、台帳の desktop へ移す。
    非公開 API を使うので失敗しうる。失敗しても起動自体は成功のまま、理由を返す。"""
    target = entry.get("desktop")
    if not target or not IS_WIN:
        return ""
    hwnd = None

    def find() -> bool:
        nonlocal hwnd
        new = {h: t for h, t in terminal_windows().items() if h not in before}
        named = [h for h, t in new.items() if entry["name"] in t]
        pick = named or (list(new) if len(new) == 1 else [])
        if pick:
            hwnd = pick[0]
        return hwnd is not None

    if not wait_until(find, timeout, interval=0.3):
        return "failed: 新しいウィンドウが見つからない"
    try:
        out = subprocess.run(["pwsh", "-NoProfile", "-File", str(APP_DIR / "windows" / "vdesk.ps1"),
                              "move", str(hwnd), str(target)],
                             capture_output=True, text=True, encoding="utf-8", errors="replace",
                             stdin=subprocess.DEVNULL, env=clean_env(), timeout=60)
    except (OSError, subprocess.TimeoutExpired) as ex:
        return f"failed: {type(ex).__name__}"
    if out.returncode != 0:
        lines = (out.stderr or out.stdout).strip().splitlines()
        return "failed: " + (lines[-1] if lines else f"終了コード {out.returncode}")
    return f"moved: {target}"


def open_window(entry: dict, prompt: str | None = None) -> None:
    """prompt を渡すと、起動直後にそれを最初の入力として送る（再起動完了の通知などに使う）。"""
    # 名前・追加引数・プロンプトには空白や日本語が入るので、コマンドラインでは渡さない。
    # 起動内容を JSON ファイルに書き、ランチャーにはそのパスだけを渡す（読んだら消す）。
    # 引数は claude にそのまま渡す配列として組み立てる。
    with edit_registry() as entries:  # フックが台帳のどの 1 件かを見分けるための、変わらない ID
        e = find_entry(entries, entry["name"])
        entry["id"] = e.setdefault("id", uuid.uuid4().hex)
    settings, extra_args = hook_settings(entry)
    resume = has_transcript(entry["sessionId"])
    claude_args = ["--name", entry["name"], "--remote-control", entry["name"]]
    claude_args += ["--resume" if resume else "--session-id", entry["sessionId"]]
    if settings:
        claude_args += ["--settings", str(settings)]
    claude_args += extra_args
    if prompt:
        claude_args.append(prompt)  # claude の位置引数 = 最初のプロンプト
    spec_dir = DATA_DIR / "launch"
    spec_dir.mkdir(parents=True, exist_ok=True)
    spec = spec_dir / f"{entry['sessionId']}.json"
    spec.write_text(json.dumps({"name": entry["name"], "cwd": entry["cwd"], "args": claude_args},
                               ensure_ascii=False), encoding="utf-8")
    if IS_WIN:
        script = APP_DIR / "windows" / "launch-session.ps1"
        cmd = ["wt.exe", "-w", "new", "--title", entry["name"], "-d", entry["cwd"],
               "pwsh", "-NoLogo", "-NoProfile", "-File", str(script), "-Spec", str(spec)]
        # wt はセミコロンをコマンド区切りとして扱うのでエスケープする
        cmd = [c.replace(";", "\\;") for c in cmd]
        subprocess.Popen(cmd, env=clean_env())
    elif IS_MAC:
        # ランチャーは css.py を動かしている Python で起動する（/usr/bin/python3 は古いかスタブのことがある）。
        # osascript の戻り値（"tab 1 of window id N"）はウィンドウ ID として控え、stop 時にそのウィンドウを閉じる
        # （Terminal は既定でプロセス終了後もウィンドウを残すため）。標準出力には流さない（--json に混ざる）。
        script = APP_DIR / "mac" / "launch-session.py"
        out = subprocess.run(["osascript", str(APP_DIR / "mac" / "open-window.applescript"),
                              sys.executable, str(script), str(spec)], check=True, env=clean_env(),
                             capture_output=True, text=True, stdin=subprocess.DEVNULL)
        m = re.search(r"window id (\d+)", out.stdout)
        if m:
            # 控えを書く前にフックが sessionId を変えていることがあるので、ロックの中で今の ID を読んで使う
            with registry_lock():
                mac_window_file(refresh(entry)["sessionId"]).write_text(m.group(1), encoding="utf-8")
    else:
        raise CssError(f"未対応の OS です: {sys.platform}")


def pid_alive(pid: int) -> bool:
    if IS_WIN:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not h:
            return False
        try:
            return k32.WaitForSingleObject(h, 0) == 0x102  # WAIT_TIMEOUT = まだ動いている
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def kill_pid(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGTERM)  # Windows では TerminateProcess になる
    except ProcessLookupError:
        pass
    except OSError as ex:  # Windows で既に終了している場合など
        if IS_WIN and getattr(ex, "winerror", None) in (5, 87):
            return
        raise


# ---------------------------------------------------------------- 操作

def wait_until(pred, timeout: float, interval: float = 2.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(interval)
    return pred()


def start(entry: dict, timeout: float = 60, prompt: str | None = None) -> dict:
    live = live_sessions()
    entry = refresh(entry)
    if entry["sessionId"] in live:
        return {"name": entry["name"], "result": "already-running"}
    before = terminal_windows() if IS_WIN and entry.get("desktop") else {}
    open_window(entry, prompt)
    desktop = move_to_desktop(entry, before)
    ok = wait_until(lambda: refresh(entry)["sessionId"] in live_sessions(), timeout)
    extra = {"desktop": desktop} if desktop else {}
    if ok:
        # 起動はしたが指定の仮想デスクトップに無いときは、見落とさないよう結果を分ける
        failed = desktop.startswith("failed")
        return {"name": entry["name"], "result": "started-desktop-failed" if failed else "started", **extra}
    return {"name": entry["name"], "result": "start-timeout", **extra,
            "hint": "初めて使うフォルダだと、ウィンドウが「このフォルダを信頼しますか？」で止まっている。"
                    "人に承認してもらってから `list` で running になったか確認する。"}


def stop(entry: dict, force: bool = False, idle_timeout: float = 1800, on_wait=None) -> dict:
    """on_wait は、作業中なので終わるのを待ち始めるときに 1 回呼ばれる（ログ用）。"""
    # claude agents は 1 回 6 秒ほどかかるので、呼ぶ回数を最小にする
    live = live_sessions()
    entry = refresh(entry)
    sid = entry["sessionId"]
    s = live.get(sid)
    deadline = time.monotonic() + idle_timeout
    waited = False
    while s and not force and s.get("status") == "busy":
        if on_wait and not waited:
            on_wait()
        waited = True
        if time.monotonic() > deadline:
            return {"name": entry["name"], "result": "busy-timeout"}
        time.sleep(5)
        live = live_sessions()
        sid = refresh(entry)["sessionId"]  # 待っている間に /clear されることがある
        s = live.get(sid)
    if not s:
        return {"name": entry["name"], "result": "not-running",
                **({"note": "作業の終わりを待っている間に、css 以外の操作で終了した"} if waited else {})}
    kill_pid(s["pid"])
    # claude agents の一覧は終了後もしばらく残るので、プロセスの消滅で判定する
    ok = wait_until(lambda: not pid_alive(s["pid"]), 30, interval=0.5)
    if ok:
        close_mac_window(refresh(entry)["sessionId"])
    return {"name": entry["name"], "result": "stopped" if ok else "stop-timeout"}


def members(group: str) -> list[dict]:
    """台帳のうち group に入っているセッション（台帳の順）。"""
    found = [e for e in load_registry() if group in e.get("groups", [])]
    if not found:
        raise CssError(f"グループ '{group}' に入っているセッションがありません")
    return found


def ensure(entry: dict) -> dict:
    """動いていればすぐ running、止まっていれば start と同じく稼働一覧に出るまで待って返す。"""
    entry = refresh(entry)
    if entry["sessionId"] in live_sessions():
        return {"name": entry["name"], "result": "running"}
    return start(entry)


def status_rows(group: str | None = None) -> list[dict]:
    live = live_sessions()
    rows = []
    for e in load_registry():
        if group and group not in e.get("groups", []):
            continue
        s = live.get(e["sessionId"])
        rows.append({**public(e), "running": bool(s), "status": s["status"] if s else "stopped",
                     "pid": s["pid"] if s else None})
    return rows


def back(entry: dict, target: str | None, force: bool = False) -> dict:
    """以前の会話に戻す。動いていれば止めて起動し直す。止まっていれば台帳だけ変え、次の起動で開く。"""
    name = entry["name"]
    live = live_sessions()
    entry = refresh(entry)
    past = [h["sessionId"] for h in reversed(entry.get("history", [])) if has_transcript(h["sessionId"])]
    found = [s for s in past if s.startswith(target)] if target else past[:1]
    if len(found) != 1:
        raise CssError(f"'{name}' の戻り先が {len(found)} 件です。`history` で確かめて sessionId を指定してください"
                       if target else f"'{name}' には戻れる以前の会話がありません")
    res = {"name": name, "from": entry["sessionId"], "to": found[0]}
    running = entry["sessionId"] in live
    if running:
        res["stop"] = stop(entry, force=force)["result"]
        if res["stop"] not in ("stopped", "not-running"):
            raise CssError(f"'{name}' を停止できなかったので戻していません（{res['stop']}）")
    with edit_registry() as entries:
        e = find_entry(entries, name)
        if any(o is not e and o["sessionId"] == found[0] for o in entries):
            raise CssError(f"{found[0]} は別のセッションの会話として台帳にあります")
        res["from"] = e["sessionId"]
        switch_session(e, found[0], "back")
    if running:
        res["start"] = start(entry)["result"]
    return res


def restart_all(update: bool, log) -> list[dict]:
    live = live_sessions()  # 先に呼ぶ（/clear で変わった sessionId を台帳に反映させてから読む）
    entries = load_registry()
    # 止まっていたもの（autostart 対象）も含めて、最後に全部起動し直す
    targets = [e for e in entries if e["sessionId"] in live or e.get("autostart", True)]
    # 制御用セッションは最後に止めて最初に起動する。先に止めると、ほかの作業が終わるのを待つ間ずっと使えず、
    # 起動に失敗したように見える
    targets.sort(key=lambda e: not _same_dir(e["cwd"], str(APP_DIR)))
    log(f"対象: {[e['name'] for e in targets]}")
    for e in reversed(targets):
        # 1 件の失敗で中断すると、止めたセッションが起動されないまま残るので、記録して続ける
        try:
            r = stop(e, on_wait=lambda: log(f"stop {e['name']}: 作業中なので終わるのを待っています（最大 30 分）"))
            log(f"stop {e['name']}: {r['result']}" + (f"（{r['note']}）" if r.get("note") else ""))
        except Exception as ex:  # noqa: BLE001
            log(f"stop {e['name']}: error {type(ex).__name__}: {ex}")
    if update:
        try:
            out = subprocess.run([claude_bin(), "update"], capture_output=True, stdin=subprocess.DEVNULL, text=True,
                                 encoding="utf-8", errors="replace", env=clean_env(), timeout=600)
            log(f"claude update (exit {out.returncode}):\n{out.stdout}{out.stderr}")
        except Exception as ex:  # noqa: BLE001
            log(f"claude update: error {type(ex).__name__}: {ex}")
    results = []
    for e in targets:
        try:
            r = start(e)
        except Exception as ex:  # noqa: BLE001
            r = {"name": e["name"], "result": f"error {type(ex).__name__}: {ex}"}
        log(f"start {e['name']}: {r['result']}" + (f" desktop={r['desktop']}" if r.get("desktop") else ""))
        results.append(r)
    return results


def spawn_detached(argv: list[str], log_path: Path, stdout_to_log: bool = False) -> None:
    """自分（制御用 claude）が停止対象に含まれても最後まで走るよう、切り離して実行する。"""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logf = open(log_path, "a", encoding="utf-8")
    kw: dict = {"stdout": logf if stdout_to_log else subprocess.DEVNULL, "stderr": logf,
                "stdin": subprocess.DEVNULL, "env": clean_env()}
    if IS_WIN:
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            subprocess.Popen(argv, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kw)
            return
        except OSError:
            pass  # ジョブからの離脱が許されない環境
        subprocess.Popen(argv, creationflags=flags, **kw)
    else:
        subprocess.Popen(argv, start_new_session=True, **kw)


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    raw = sys.argv[1:] if argv is None else argv
    if len(raw) == 3 and raw[0] == HOOK_CMD:
        return on_session_start(raw[1], raw[2])
    # pythonw（タスクスケジューラから起動）では出力先が無く、エラーも消えてしまうのでログへ書く
    if sys.stdout is None or sys.stderr is None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        f = open(LOG_DIR / f"css-{dt.datetime.now():%Y%m%d}.log", "a", encoding="utf-8")
        f.write(f"\n[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] css {' '.join(sys.argv[1:])}\n")
        sys.stdout = sys.stdout or f
        sys.stderr = sys.stderr or f
    p = argparse.ArgumentParser(prog="css", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--json", action="store_true", help="JSON で出力する")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list").add_argument("--group", help="このグループのセッションだけ表示する")
    a = sub.add_parser("add")
    a.add_argument("name")
    a.add_argument("cwd")
    a.add_argument("--start", action="store_true")
    a.add_argument("--no-autostart", action="store_true")
    a.add_argument("--desktop", help="Windows: 起動先の仮想デスクトップ（名前か 1 始まりの番号）")
    a.add_argument("--group", action="append", default=[], dest="groups",
                   help="入れるグループ（複数回指定できる）")
    a.add_argument("--arg", action="append", default=[], dest="args",
                   help="claude に渡す追加引数（例: --arg=--model --arg=opus）")
    ad = sub.add_parser("adopt")
    ad.add_argument("name")
    ad.add_argument("--move", action="store_true",
                    help="今の場所で止めて、すぐ独立したウィンドウで起動し直す")
    for cmd_name, help_text in (("start", "起動（会話があれば --resume で引き継ぐ）"),
                                ("ensure", "動いていればそのまま、止まっていれば起動して返す")):
        sp = sub.add_parser(cmd_name, help=help_text)
        sp.add_argument("name", nargs="?")
        sp.add_argument("--group", help="名前の代わりに、このグループのセッション全部を対象にする")
    rs = sub.add_parser("restart")
    rs.add_argument("name")
    rs.add_argument("--force", action="store_true", help="busy でも待たずに止める")
    rs.add_argument("--detach", action="store_true",
                    help="切り離して実行（制御用セッションが自分自身を再起動するとき）")
    rs.add_argument("--notify", metavar="NAME",
                    help="再起動後のセッションに、NAME へ完了を SendMessage させる")
    s = sub.add_parser("stop")
    s.add_argument("name", nargs="?")
    s.add_argument("--group", help="名前の代わりに、このグループのセッション全部を対象にする")
    s.add_argument("--force", action="store_true", help="busy でも待たずに止める")
    rm = sub.add_parser("remove")
    rm.add_argument("name")
    rm.add_argument("--force", action="store_true", help="busy でも待たずに止めて削除する")
    st = sub.add_parser("set")
    st.add_argument("name")
    g = st.add_mutually_exclusive_group()
    g.add_argument("--autostart", dest="autostart", action="store_true", default=None)
    g.add_argument("--no-autostart", dest="autostart", action="store_false")
    st.add_argument("--arg", action="append", default=[], dest="args",
                    help="claude に渡す追加引数を置き換える（例: --arg=--model --arg=haiku）")
    st.add_argument("--clear-args", action="store_true", help="追加引数を空にする")
    st.add_argument("--desktop", help="Windows: 起動先の仮想デスクトップ（名前か番号）")
    st.add_argument("--clear-desktop", action="store_true", help="起動先の仮想デスクトップ指定を外す")
    st.add_argument("--group", action="append", default=[], dest="add_groups",
                    help="グループに入れる（複数回指定できる）")
    st.add_argument("--ungroup", action="append", default=[], dest="remove_groups",
                    help="グループから外す（複数回指定できる）")
    st.add_argument("--clear-groups", action="store_true", help="すべてのグループから外す")
    sub.add_parser("history", help="これまでの会話の一覧").add_argument("name")
    bk = sub.add_parser("back", help="以前の会話に戻す")
    bk.add_argument("name")
    bk.add_argument("session", nargs="?", help="戻り先の sessionId（先頭の数文字でよい。省略時は 1 つ前）")
    bk.add_argument("--force", action="store_true", help="busy でも待たずに止める")
    sub.add_parser("desktops", help="Windows: 仮想デスクトップの一覧")
    rst = sub.add_parser("restore")
    rst.add_argument("--update", action="store_true", help="起動する前に claude update する")
    rst.add_argument("--delay", type=int, default=0, metavar="SEC",
                     help="始める前に待つ秒数（ログイン直後はネットワーク等が未準備のことがあるため）")
    r = sub.add_parser("restart-all")
    r.add_argument("--no-update", action="store_true")
    r.add_argument("--foreground", action="store_true", help="切り離さずにこのプロセスで実行")
    r.add_argument("--log", help="ログファイルのパス（省略時は logs/restart-<日時>.log）")
    # --json はサブコマンドの前後どちらに書いてもよい
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv
    args = p.parse_args([a for a in argv if a != "--json"])
    args.json = as_json

    def emit(obj, text: str) -> None:
        print(json.dumps(obj, ensure_ascii=False, indent=2) if args.json else text)

    try:
        if args.cmd == "list":
            if args.group:
                members(args.group)  # グループが空ならエラーにする
            rows = status_rows(args.group)
            emit(rows, "\n".join(
                f"{'●' if r['running'] else '○'} {r['name']:<28} {r['status']:<8} {r['cwd']}"
                + (f"  [{', '.join(r['groups'])}]" if r.get("groups") else "")
                for r in rows) or "(台帳は空です)")
        elif args.cmd in ("start", "stop", "ensure"):
            if bool(args.name) == bool(args.group):
                raise CssError("セッション名か --group のどちらか一方を指定してください")
            targets = members(args.group) if args.group else [find_entry(load_registry(), args.name)]
            if args.cmd == "start":
                res = [start(e) for e in targets]
            elif args.cmd == "ensure":
                res = [ensure(e) for e in targets]
            else:
                res = [stop(e, force=args.force) for e in targets]
            lines = "\n".join(f"{r['name']}: {r['result']}"
                              + (f"（desktop {r['desktop']}）" if r.get("desktop") else "")
                              + (f"\n{r['hint']}" if r.get("hint") else "") for r in res)
            # 名前指定なら 1 件のオブジェクト、--group なら配列で返す
            emit(res if args.group else res[0], lines)
        elif args.cmd == "add":
            cwd = str(Path(args.cwd).expanduser().resolve())
            if not Path(cwd).is_dir():
                raise CssError(f"ディレクトリがありません: {cwd}")
            entry = {"name": args.name, "cwd": cwd, "sessionId": str(uuid.uuid4()),
                     "autostart": not args.no_autostart, "args": args.args}
            if args.desktop:
                entry["desktop"] = args.desktop
            if args.groups:
                entry["groups"] = list(dict.fromkeys(args.groups))
            with edit_registry() as entries:
                if any(e["name"] == args.name for e in entries):
                    raise CssError(f"'{args.name}' は登録済みです")
                entries.append(entry)
            res = {"added": entry}
            if args.start:
                res["start"] = start(entry)
            emit(res, f"登録しました: {args.name}" + (f"（{res['start']['result']}）" if args.start else ""))
        elif args.cmd == "adopt":
            if any(e["name"] == args.name for e in load_registry()):
                raise CssError(f"'{args.name}' は登録済みです")
            match = [s for s in live_sessions().values() if s.get("name") == args.name]
            if len(match) != 1:
                raise CssError(f"稼働中で名前が '{args.name}' のセッションが {len(match)} 件です")
            m = match[0]
            entry = {"name": args.name, "cwd": m["cwd"], "sessionId": m["sessionId"],
                     "autostart": True, "args": []}
            with edit_registry() as entries:
                if any(e["name"] == args.name for e in entries):
                    raise CssError(f"'{args.name}' は登録済みです")
                entries.append(entry)
            res = {"adopted": entry}
            if args.move:
                # 今の場所（VS Code など）で止めて、独立したウィンドウで会話の続きから起動する
                res["stop"] = stop(entry)["result"]
                if res["stop"] in ("stopped", "not-running"):
                    s = start(entry)
                    res["start"] = s["result"]
                    if s.get("desktop"):
                        res["desktop"] = s["desktop"]
                emit(res, f"取り込みました: {args.name}（stop: {res['stop']}, start: {res.get('start', '-')}）")
            else:
                emit(res, f"取り込みました: {args.name}（次回の再起動からウィンドウで動きます）")
        elif args.cmd == "restart":
            entry = find_entry(load_registry(), args.name)
            if args.detach:
                # 自分自身（制御用セッション）を再起動するときは、止められても最後まで走るよう切り離す
                log_path = LOG_DIR / f"restart-{dt.datetime.now():%Y%m%d-%H%M%S}.log"
                child = [sys.executable, str(Path(__file__).resolve()), "--json", "restart", args.name]
                if args.notify:
                    child += ["--notify", args.notify]
                spawn_detached(child, log_path, stdout_to_log=True)
                emit({"result": "spawned", "log": str(log_path)},
                     f"{args.name} の再起動をバックグラウンドで開始しました。ログ: {log_path}")
            else:
                r = {"name": args.name, "stop": stop(entry, force=args.force)["result"]}
                if r["stop"] in ("stopped", "not-running"):
                    prompt = None
                    if args.notify:
                        prompt = (f"[claude-session-starter] 再起動が完了しました。"
                                  f"{args.notify} に SendMessage（宛先は名前）で、再起動が終わって"
                                  f"稼働中であることを知らせてください。確かめた事実だけを書き、"
                                  f"相手に届いたかどうかなど自分にわからないことは書かないでください。")
                    s = start(entry, prompt=prompt)
                    r["start"] = s["result"]
                    if s.get("desktop"):
                        r["desktop"] = s["desktop"]
                emit(r, f"{args.name}: stop={r['stop']} start={r.get('start', '-')}"
                        + (f" desktop={r['desktop']}" if r.get("desktop") else ""))
        elif args.cmd == "remove":
            # 動いていれば先に止める（作業中なら終わるまで待つ）。止められなければ削除しない
            r = stop(find_entry(load_registry(), args.name), force=args.force)
            if r["result"] not in ("stopped", "not-running"):
                raise CssError(f"'{args.name}' を停止できなかったので削除していません（{r['result']}）")
            with edit_registry() as entries:
                e = find_entry(entries, args.name)
                entries.remove(e)
            if e.get("id"):
                (DATA_DIR / "hooks" / f"{e['id']}.json").unlink(missing_ok=True)
            emit({"removed": args.name, "stop": r["result"]},
                 f"停止して台帳から削除しました: {args.name}（会話は残っています）")
        elif args.cmd == "set":
            with edit_registry() as entries:
                e = find_entry(entries, args.name)
                if args.autostart is not None:
                    e["autostart"] = args.autostart
                if args.clear_groups:
                    e.pop("groups", None)
                if args.add_groups or args.remove_groups:
                    gs = [g for g in e.get("groups", []) if g not in args.remove_groups]
                    gs += [g for g in args.add_groups if g not in gs]
                    if gs:
                        e["groups"] = gs
                    else:
                        e.pop("groups", None)
                if args.clear_desktop:
                    e.pop("desktop", None)
                if args.desktop:
                    e["desktop"] = args.desktop
                if args.clear_args:
                    e["args"] = []
                if args.args:
                    e["args"] = args.args
            emit(public(e), f"{args.name}: autostart={'on' if e.get('autostart', True) else 'off'} "
                    f"args={e.get('args', [])} desktop={e.get('desktop', '-')} groups={e.get('groups', [])}"
                    f"（args / desktop の変更は次の起動から有効）")
        elif args.cmd == "history":
            live_sessions()  # フックの付いていないセッションの切り替わりもここで反映する
            e = find_entry(load_registry(), args.name)
            rows = [{"sessionId": e["sessionId"], "current": True, "hasTranscript": has_transcript(e["sessionId"])}]
            rows += [{**h, "current": False, "hasTranscript": has_transcript(h["sessionId"])}
                     for h in reversed(e.get("history", []))]
            emit(rows, "\n".join(
                f"{'●' if h['current'] else '○'} {h['sessionId']}  "
                + ("今の会話" if h["current"] else f"{h['until']} まで（{h['reason']}）")
                + ("" if h["hasTranscript"] else "  ※会話の記録なし") for h in rows))
        elif args.cmd == "back":
            r = back(find_entry(load_registry(), args.name), args.session, force=args.force)
            emit(r, f"{r['name']}: {r['from']} -> {r['to']}"
                    + (f"（start: {r['start']}）" if "start" in r else "（次の起動で開きます）"))
        elif args.cmd == "desktops":
            if not IS_WIN:
                raise CssError("仮想デスクトップの指定は Windows のみ対応です")
            out = subprocess.run(["pwsh", "-NoProfile", "-File", str(APP_DIR / "windows" / "vdesk.ps1"), "list"],
                                 capture_output=True, text=True, encoding="utf-8", errors="replace",
                                 stdin=subprocess.DEVNULL, env=clean_env(), timeout=60)
            if out.returncode != 0:
                raise CssError("仮想デスクトップを取得できません: " + (out.stderr or out.stdout).strip())
            rows = json.loads(out.stdout)
            emit(rows, "\n".join(f"{r['index']}: {r['name'] or '(名前なし)'}" for r in rows))
        elif args.cmd == "restore":
            if args.delay > 0:
                time.sleep(args.delay)
            if args.update:
                subprocess.run([claude_bin(), "update"], stdin=subprocess.DEVNULL, env=clean_env(), timeout=600,
                               stdout=subprocess.DEVNULL if args.json or not sys.stdout else None)
            live = live_sessions()
            res = [start(e) for e in load_registry()
                   if e.get("autostart", True) and e["sessionId"] not in live]
            # ログイン時にログファイルへ追記されていくので、行頭に時刻を付ける
            ts = f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] restore: "
            emit(res, "\n".join(ts + f"{r['name']}: {r['result']}"
                                + (f" desktop={r['desktop']}" if r.get("desktop") else "") for r in res)
                 or ts + "起動が必要なセッションはありません")
        elif args.cmd == "restart-all":
            log_path = Path(args.log) if args.log else \
                LOG_DIR / f"restart-{dt.datetime.now():%Y%m%d-%H%M%S}.log"
            if args.foreground:
                LOG_DIR.mkdir(parents=True, exist_ok=True)

                def log(msg: str) -> None:
                    line = f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
                    with open(log_path, "a", encoding="utf-8") as f:
                        f.write(line + "\n")
                    if sys.stdout:  # pythonw では None
                        print(line, flush=True)
                restart_all(not args.no_update, log)
            else:
                child = [sys.executable, str(Path(__file__).resolve()), "restart-all",
                         "--foreground", "--log", str(log_path)]
                if args.no_update:
                    child.append("--no-update")
                spawn_detached(child, log_path.with_suffix(".stderr.log"))
                emit({"result": "spawned", "log": str(log_path)},
                     f"再起動をバックグラウンドで開始しました。ログ: {log_path}")
        return 0
    except CssError as ex:
        emit({"error": str(ex)}, f"エラー: {ex}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
