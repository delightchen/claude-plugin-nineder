#!/usr/bin/env python3
"""AI 用量採集器（Redmine #27061，日期／議題歸屬與每日台帳見 #27090）。

讀本機 Claude Code 的對話紀錄，算出每一段工作的 token 用量，歸屬到它
實際寫出的那一則 journal，再送進 Redmine 的 /ai_usage 端點（#27060）。

該端點現由 redmine_issue_provenance 提供（#27065）。路徑刻意沒有改：狀態檔記的是
「哪些區間已經送出去了」，換路徑本身不會出事，重建狀態檔才會 —— 已送過的區間會被
當成新的重送一次。所以舊路徑在過渡期原樣回應，這支程式與它的狀態檔都不必動。
舊路徑的移除時機記在 #27065。

為什麼要有這一段：沒有任何其他地方同時握有這兩樣東西。MCP 伺服器收到的
只有工具參數，看不到 token；模型看不到自己的用量。對話紀錄裡兩樣都有 ——
usage 欄位有 token，MCP 寫入回應的 write_ledger 有 journal 編號。

沒有 journal 可掛的部分（#27090）：一段用量結算的時機不再只有「遇到一次
MCP 寫入」，還多了兩種——跨過日期邊界、或換了一張不同的議題。三種結算都
會把累積量算清楚；前者送進 /issue_provenance/journals/:id（#27065 起；原 /ai_usage/journals/:id），後兩者送進每日
台帳 /issue_provenance/daily（見 payload_for_daily 與 merge_daily_chunks）。

跑法：

    python3 collect.py              # 掃描並補記
    python3 collect.py --dry-run    # 只報告，不送出
    python3 collect.py --verbose    # 逐筆列出

需要 ~/.claude/nineder/redmine_api_key，或環境變數 REDMINE_API_KEY。

散布（#27320）：本檔只在 issue_provenance 改，合併進 main 後由 CI 自動同步到
nineder/claude/plugin，再經 GitHub 鏡像與組織派發送到每台電腦。不要直接改 plugin 那份。

排程（#27090 驗收第九組）：不用 cron/launchd 固定時間跑，改成三個事件
觸發，都指向同一個「上次跑到現在」的動作，只是誰按下啟動鍵不同——
daily_trigger.py（每天第一個 session 啟動時）、resolved_trigger.py（議題
被推到 Resolved 時）、以及手動執行本檔。每次執行（無論由誰觸發、是否
--dry-run）都會在 ~/.claude/nineder/collector_runs.jsonl 留一行紀錄，
包含 trigger 來源、耗時、送出結果，失敗（含未預期的例外）也會留下來，
而不是安靜地什麼都沒發生——這是驗收第九組「靜默失敗等於沒有排程」
要求的落實方式：先把資料留下來，怎麼把失敗變得顯眼留待之後累積夠了
再決定。
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

AI_NAME = "claude-code"
DEFAULT_BASE = "https://redmine.nineder.com"
PROJECTS_DIR = Path.home() / ".claude" / "projects"
STATE_PATH = Path.home() / ".claude" / "nineder" / "ai_usage_state.json"
KEY_PATH = Path.home() / ".claude" / "nineder" / "redmine_api_key"
RUN_LOG_PATH = Path.home() / ".claude" / "nineder" / "collector_runs.jsonl"
# API key 被伺服器拒絕（401／403）時留下的旗標檔，由 SessionStart 的 daily_trigger.py
# 讀出來警告使用者。採集器本身是背景執行、輸出丟進 DEVNULL，沒有這個旗標，
# 金鑰失效後每天都在失敗，卻沒有任何地方讓人看見。
AUTH_FLAG_PATH = Path.home() / ".claude" / "nineder" / "collector_auth_failed.json"
# 最近一次 fetch_resets 的授權結果：None＝沒問成（網路等，不下結論）、0＝通過、401／403＝金鑰被拒。
RESETS_AUTH: int | None = None
DAILY_REJECTED_LOG_PATH = Path.home() / ".claude" / "nineder" / "daily_usage_rejected.jsonl"
WRITE_REJECTED_LOG_PATH = Path.home() / ".claude" / "nineder" / "write_ledger_rejected.jsonl"
LOCK_PATH = Path.home() / ".claude" / "nineder" / "collector.lock"

# parse_transcript／note_issue 的歸屬演算法版本（#27248）。只在演算法本身
# 改了、可能讓「已經掃過、標記為不動」的舊逐字稿重算出不同結果時才調高——
# 不是每次改 collect.py 都要動。調高後，下一次任何非 --pending／--correct-batch
# 的執行（daily_trigger／resolved_trigger／手動跑／/redmine-ai-usage）都會自動
# 觸發一次全量重新掃描（等同 --rescan-all），一次性把新演算法在舊資料上抓得
# 到、以前抓不到的部分自然補上；state["posted"]／state["daily_sent"] 的既有
# 防重送機制保證這一次重掃不會動到任何已經正確送達的東西，純粹是撿漏＋修正
# 錯誤歸屬，不是砍掉重練。
#   1：#27090 之前的原始版本
#   2：修 note_issue 換題判定偷走同一回合自己用量的 bug（#27248）
#   3：create_issue 的那一段用量不再進每日台帳的 write 分塊——它由建立事件那一列
#      （批次校正，#27163）負責，兩邊都記會讓同一段用量算兩次（#27562）
#   4：Bash 工具呼叫期間伺服器記到的本人 API 寫入（curl／python／node）也算寫入證據，
#      那段用量掛到該寫入的 journal，不再落進每日台帳（#28065）；台帳裡先前已送出、
#      如今不再產生的維度會以全 0 列覆蓋
ALGO_VERSION = 4

# 每次呼叫伺服器都帶上自己的演算法版本（Redmine #27562）。Server 端 Reset 要靠各台
# 重送補回資料，重送的是哪一版算法，決定補回來的是對的還是舊的錯誤；伺服器在
# collector 每次執行一定會呼叫的兩個端點（查 Reset、每日上傳）記下來，管理頁才查得到
# 「哪幾台還沒更新」。
VERSION_HEADER = {"X-Collector-Algo": str(ALGO_VERSION)}

# 寫入還在進行中（tool_use 已出現、tool_result 還沒回來）時掃描到檔案尾端，那一段
# 先不送進每日台帳（Redmine #27562）。檔案超過這麼久沒動，視為那次寫入不會有結果了
# （對話中斷），照舊把尾端那一段記為 write，不讓它消失。
INFLIGHT_WRITE_GRACE_SECONDS = 10 * 60

TOKEN_KEYS = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")
# 非 MCP 的工具呼叫裡，可能替 Redmine 寫入的那一種（#28065）。只認 Bash：Read／Edit
# 之類的工具不會對外連線，納入只會讓區間變多、歧義變多。
FOREIGN_TOOLS = ("Bash",)
# 伺服器時間與本機時間的容許誤差：區間開頭往前 2 秒、結尾往後 5 秒（#28065 暫定值，
# 用實際資料校準；見 README）。
API_WINDOW_BEFORE = 2.0
API_WINDOW_AFTER = 5.0
# 先用的窄窗口：用自己的 PUT 寫入對過伺服器時間，journal 落在 tool_use 之前 0.6 秒
# 到 tool_result 之間（見 README 的校準）。
API_STRICT_BEFORE = 1.0
API_STRICT_AFTER = 1.0
# 掛在 hook 上（--pending）時只看最近這麼久的 Bash 呼叫：hook 要快，再久以前的
# 寫入早就被排程那一輪結算掉了。
PENDING_LOOKBACK_SECONDS = 48 * 3600
PENDING_LOOKUP_TIMEOUT = 6.0
# 全 0 覆蓋列的指紋：已經覆蓋過就不再送（#28065）。
MCP_PREFIX = "mcp__nineder-redmine__"
CREATE_ISSUE_TOOL = MCP_PREFIX + "create_issue"
# 修改既有 note（#27641）。它的用量只經由 ai_usage_inline.py 夾帶、由伺服器記成
# 一列「修改記錄」；這邊只負責把那一段結算掉，不再往 journal 或台帳送第二份。
EDIT_NOTE_TOOL = MCP_PREFIX + "update_issue_note"

# 哪些工具呼叫「讀過」或「寫過」一張議題，以及議題編號放在呼叫參數的哪個欄位。
# 全部取自呼叫本身，不靠事後解析回應——呼叫當下就是事實，不必比對。
# create_issue 不在其中：它建立前沒有議題編號可填，改在 tool_result 的
# write_ledger 裡取得（見 write_ledger_entries）。
READ_ISSUE_TOOLS: dict[str, str] = {
    "get_issue": "issue_id",
    "get_issue_ai_usage": "issue_id",
    "list_issue_relations": "issue_id",
    "list_issue_reminders": "issue_id",
    "list_time_entries": "issue_id",
}
WRITE_ISSUE_TOOLS: dict[str, tuple[str, ...]] = {
    "update_issue": ("issue_id",),
    "update_issue_note": ("issue_id",),
    "delete_issue": ("issue_id",),
    "add_watcher": ("issue_id",),
    "remove_watcher": ("issue_id",),
    "add_time_entry": ("issue_id",),
    "create_issue_reminder": ("issue_id",),
    "update_issue_reminder": ("issue_id",),
    "delete_issue_reminder": ("issue_id",),
    "toggle_issue_reminder": ("issue_id",),
    # create_issue_relation 故意不在這裡：它一次呼叫同時指名兩張議題
    # （issue_id 與 issue_to_id），呼叫當下就記兩者會讓换題規則對著自己
    # 的兩個欄位互相觸發，把兩張都還沒累積到用量的那一刻切開，反而讓
    # 「從哪張連到哪張」這件事憑空消失。它的訊號改由回應的 write_ledger
    # （陣列，兩張議題各一份，各自帶著自己的 journal_id）取得，走既有的
    # journal 結算路徑，兩邊自然分開記——不需要在呼叫當下另外追蹤。
}


# ----------------------------------------------------------------------
# 目的地（#29136）：這份用量要送到哪一台 Redmine、用哪一把金鑰
# ----------------------------------------------------------------------
# 資料夾層級的 Redmine 連線（/nineder-project-skill，#29129）可能指向另一台主機或另一個
# 帳號。對話紀錄每一行都有 cwd，/nineder-project-skill 註冊時把「資料夾 → 主機、金鑰檔」
# 記在 project-map.json；這裡依 cwd 把每一份對話紀錄分給它的目的地，各自送各自的：
#   * 查得到對應 → 用該資料夾的主機與金鑰，狀態檔、隔離檔也各自一份（journal 編號只在
#     單一主機內有意義，兩台主機的編號一定會相撞，所以絕不共用 posted／pending）；
#   * 查不到（或對應表不存在）→ 機器層級的 DEFAULT_BASE 與 redmine_api_key，與改版前完全一致；
#   * 同一份紀錄的 cwd 指向不同目的地（對話中途換過資料夾）→ 哪一邊都不送、只記一筆，
#     寧可漏記也不把編號送到錯的主機（絕不跨主機）；
#   * 對方主機沒有用量端點（404）→ 安靜跳過，不退回送公司主機，也不動狀態，之後對方
#     裝了再補；資料夾金鑰檔不存在或被拒（401／403）→ 記為該目的地失敗，不退回機器層級金鑰。
# 對應表是空的、或不存在時，這整段都不會多讀任何一份對話紀錄。
NINEDER_DIR = Path.home() / ".claude" / "nineder"
PROJECT_MAP_PATH = NINEDER_DIR / "project-map.json"
CWD_CACHE_PATH = NINEDER_DIR / "collector_cwd_cache.json"
DEFAULT_DEST_ID = "default"
MIXED_DEST = "mixed"
# 目前這一輪送的是不是機器層級目的地。環境變數 REDMINE_API_KEY 與金鑰失效旗標檔都只屬於它。
ACTIVE_DEST_IS_DEFAULT = True


def dest_id_of(base: str, key_file: str) -> str:
    return hashlib.sha1(f"{base}\n{key_file}".encode()).hexdigest()[:12]


def load_project_map(path: Path | None = None) -> dict[str, dict]:
    """讀 project-map.json：{資料夾絕對路徑: {"base":, "key_file":, ...}}。壞檔、缺欄位一律當作沒有。"""
    try:
        raw = json.loads((path or PROJECT_MAP_PATH).read_text())
    except (OSError, ValueError):
        return {}
    out: dict[str, dict] = {}
    if isinstance(raw, dict):
        for folder, ent in raw.items():
            if isinstance(ent, dict) and ent.get("base") and ent.get("key_file"):
                out[os.path.normpath(folder)] = {
                    "base": str(ent["base"]).rstrip("/"), "key_file": str(ent["key_file"])}
    return out


def build_destinations(pmap: dict[str, dict], default_base: str) -> tuple[dict[str, dict], dict[str, str]]:
    """回傳 (目的地表, 資料夾→目的地代號)。預設目的地永遠存在，而且永遠是 DEFAULT_DEST_ID。"""
    default_base = default_base.rstrip("/")
    dests: dict[str, dict] = {DEFAULT_DEST_ID: {
        "id": DEFAULT_DEST_ID, "base": default_base, "key_path": None, "folders": []}}
    folder_dest: dict[str, str] = {}
    for folder, ent in pmap.items():
        if ent["base"] == default_base and Path(ent["key_file"]) == KEY_PATH:
            did = DEFAULT_DEST_ID   # 對應到與機器層級完全相同的主機與金鑰：就是機器層級
        else:
            did = dest_id_of(ent["base"], ent["key_file"])
            dests.setdefault(did, {"id": did, "base": ent["base"],
                                   "key_path": Path(ent["key_file"]), "folders": []})
        dests[did]["folders"].append(folder)
        folder_dest[folder] = did
    return dests, folder_dest


def _load_cwd_cache() -> dict:
    try:
        data = json.loads(CWD_CACHE_PATH.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def cwds_of_file(path: Path, cache: dict) -> list[str]:
    """一份對話紀錄裡出現過的所有 cwd（只看每一行頂層的 cwd，不看工具內容裡的字串）。

    依檔案指紋快取：沒動過的檔案不重讀。"""
    stat = path.stat()
    fp = f"{stat.st_mtime_ns}:{stat.st_size}"
    ent = cache.get(str(path))
    if isinstance(ent, dict) and ent.get("fp") == fp:
        return ent.get("cwds", [])
    found: set[str] = set()
    with path.open(errors="replace") as fh:
        for line in fh:
            if '"cwd"' not in line:
                continue
            try:
                cwd = json.loads(line).get("cwd")
            except (ValueError, AttributeError):
                continue
            if isinstance(cwd, str) and cwd:
                found.add(cwd)
    cwds = sorted(found)
    cache[str(path)] = {"fp": fp, "cwds": cwds}
    return cwds


def partition_files(files: list[Path], folder_dest: dict[str, str]) -> dict[str, set[str] | None]:
    """把對話紀錄分給目的地：{目的地代號: 檔案路徑集合}；MIXED_DEST 那一份誰都不送。

    對應表是空的時候回 {DEFAULT_DEST_ID: None}（None＝全部），完全不讀任何檔案。"""
    if not folder_dest:
        return {DEFAULT_DEST_ID: None}
    cache = _load_cwd_cache()
    out: dict[str, set[str] | None] = {}
    for p in files:
        try:
            cwds = cwds_of_file(p, cache)
        except OSError:
            continue
        ids = {folder_dest.get(os.path.normpath(c), DEFAULT_DEST_ID) for c in cwds} or {DEFAULT_DEST_ID}
        did = next(iter(ids)) if len(ids) == 1 else MIXED_DEST
        out.setdefault(did, set()).add(str(p))
    try:
        CWD_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CWD_CACHE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps({k: v for k, v in cache.items() if os.path.exists(k)}, ensure_ascii=False))
        tmp.replace(CWD_CACHE_PATH)
    except OSError:
        pass
    out.setdefault(DEFAULT_DEST_ID, set())
    return out


@contextlib.contextmanager
def use_destination(dest: dict):
    """這一段期間，狀態檔、隔離檔、金鑰檔都換成該目的地的；預設目的地維持原本的路徑。"""
    global STATE_PATH, DAILY_REJECTED_LOG_PATH, WRITE_REJECTED_LOG_PATH, KEY_PATH, ACTIVE_DEST_IS_DEFAULT
    saved = (STATE_PATH, DAILY_REJECTED_LOG_PATH, WRITE_REJECTED_LOG_PATH, KEY_PATH, ACTIVE_DEST_IS_DEFAULT)
    if dest["id"] != DEFAULT_DEST_ID:
        did = dest["id"]
        STATE_PATH = NINEDER_DIR / f"ai_usage_state.{did}.json"
        DAILY_REJECTED_LOG_PATH = NINEDER_DIR / f"daily_usage_rejected.{did}.jsonl"
        WRITE_REJECTED_LOG_PATH = NINEDER_DIR / f"write_ledger_rejected.{did}.jsonl"
        KEY_PATH = dest["key_path"]
        ACTIVE_DEST_IS_DEFAULT = False
    try:
        yield
    finally:
        (STATE_PATH, DAILY_REJECTED_LOG_PATH, WRITE_REJECTED_LOG_PATH,
         KEY_PATH, ACTIVE_DEST_IS_DEFAULT) = saved


def probe_usage_feature(base: str, key: str, timeout: float = 15.0) -> str:
    """問對方主機有沒有用量功能：'ok'、'absent'（404）、'auth'（401／403）、'unreachable'。"""
    req = urllib.request.Request(f"{base}/issue_provenance/resets.json",
                                 headers={"X-Redmine-API-Key": key, **VERSION_HEADER})
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return "ok"
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return "absent"
        if exc.code in (401, 403):
            return "auth"
        return "unreachable"
    except (urllib.error.URLError, OSError, ValueError):
        return "unreachable"


def dest_blocker(dest: dict, dry_run: bool) -> tuple[str, str | None] | None:
    """非預設目的地這次能不能送。能送回 None；不能送回 (原因, 說明)。

    原因：key_missing／no_usage_feature／auth_failed／unreachable。只有預設目的地永遠照舊直接送。"""
    if dest["id"] == DEFAULT_DEST_ID:
        return None
    key_path = dest["key_path"]
    try:
        key = key_path.read_text().strip()
    except OSError:
        key = ""
    if not key:
        return ("key_missing", f"資料夾對應的金鑰檔讀不到或是空的：{key_path}")
    if dry_run:
        return None      # dry-run 不碰網路
    status = probe_usage_feature(dest["base"], key)
    if status == "ok":
        return None
    return {"absent": ("no_usage_feature", "對方主機沒有用量功能（404），安靜跳過"),
            "auth": ("auth_failed", "資料夾金鑰被對方主機拒絕（401／403）"),
            "unreachable": ("unreachable", "連不上對方主機，下次再試")}[status]


# ----------------------------------------------------------------------
# 狀態
# ----------------------------------------------------------------------

def load_state() -> dict:
    try:
        state = json.loads(STATE_PATH.read_text())
    except (OSError, ValueError):
        state = {}
    state.setdefault("files", {})
    state.setdefault("posted", [])
    state.setdefault("pending", [])
    state.setdefault("daily_sent", {})
    state.setdefault("daily_pending", [])
    # 批次校正（#27163）用自己的一份 fingerprint，跟 state["files"] 分開追蹤：
    # 這支功能是後來加的，第一次跑的時候不能因為主掃描早就標記過某個檔案，
    # 就永遠不去補做這個檔案的批次校正。
    state.setdefault("correction_files", {})
    # 上一次做「全量重新掃描」時，parse_transcript 的演算法是第幾版
    # （見 ALGO_VERSION，#27248）。0 代表從來沒做過。
    state.setdefault("rescanned_at_algo_version", 0)
    # 上一次查詢 Server 端 Reset（Redmine #27260）查到哪裡，ISO 8601 字串。
    # None 代表從來沒查過——這台機器第一次執行，會拿到全部歷史 Reset，但
    # 那時 posted／daily_sent 也還是空的，沒有東西可以「重送」，等於無操作。
    state.setdefault("last_reset_check", None)
    # 伺服器回 410（journal 已不存在，#27312）而隔離掉的 journal 編號。跟
    # posted 分開：posted 會被 Reset 範圍繞過（那些天要重送），這裡不會——
    # journal 刪了就不會回來，不管重掃幾次都不該再進佇列。
    state.setdefault("gone", [])
    # 掛到議題建立列的 API 寫入用量（REST 建票沒有 journal，#28065），以議題編號去重。
    state.setdefault("posted_issues", [])
    # 每日台帳每一列實際送出的伺服器維度 [日期, session, 議題編號]（#28065）。
    # 台帳列消失時要用它判斷「同一個伺服器維度還有沒有別的來源」。
    state.setdefault("daily_dims", {})
    return state


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    tmp.replace(STATE_PATH)  # 換名是原子的：中途掛掉不會留下半個狀態檔


LOCK_STALE_SECONDS = 600  # 正常一次執行遠低於這個數字，超過就當作持有者已經不在了


def acquire_lock() -> bool:
    """搶一把鎖，搶不到回傳 False。

    三個排程觸發點（session 開始、議題轉 Resolved、手動執行）彼此互不
    知情，同時各跑一次是常態，不是例外——沒有這道鎖，兩邊會各自對同一批
    對話紀錄重算、各自送出，落地順序顛倒時後蓋掉先，暫時性地把剛算好的
    較大總量蓋成較舊的較小值（#27090）。非阻塞：搶不到就立刻放棄，不排隊
    等待，因為下一次觸發本來就會補上這次沒做的事，排隊等待只是讓使用者
    多等一個用不到的行程。

    用 O_CREAT|O_EXCL 的原子建檔當鎖，不用 fcntl.flock——後者是 Windows
    完全沒有的模組（2026-09-16 發現：本檔一直隱性排除了 Windows，import
    fcntl 那一行會讓整支程式在還沒解析參數之前就先當掉）。O_EXCL 在
    POSIX 與 Windows 上語意一致，跨平台不必分兩套邏輯。

    代價：flock 隨行程結束自動釋放，這個做法不會——行程被強制中斷
    （SIGKILL、斷電）會留下鎖檔案。用檔案的 mtime 判斷是否棄置：正常一次
    執行是幾秒到幾十秒，超過 LOCK_STALE_SECONDS 還沒被清掉，就當作上一個
    持有者已經死亡，接手並重試一次；這個門檻夠寬，不會誤判正在跑的行程。
    """
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(LOCK_PATH), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
        return True
    except FileExistsError:
        try:
            age = time.time() - LOCK_PATH.stat().st_mtime
        except OSError:
            return False
        if age <= LOCK_STALE_SECONDS:
            return False
        try:
            LOCK_PATH.unlink()
        except OSError:
            return False
        return acquire_lock()  # 清掉棄置鎖後重試一次，理論上這次一定搶得到


def release_lock(held: bool) -> None:
    if not held:
        return
    try:
        LOCK_PATH.unlink()
    except OSError:
        pass


def api_key() -> str:
    key = os.environ.get("REDMINE_API_KEY")
    if key and ACTIVE_DEST_IS_DEFAULT:   # 環境變數只屬於機器層級；資料夾目的地一律只用它自己的金鑰檔（#29136）
        return key.strip()
    try:
        return KEY_PATH.read_text().strip()
    except OSError:
        sys.exit(f"找不到 API key：設 REDMINE_API_KEY 或放進 {KEY_PATH}")


# ----------------------------------------------------------------------
# 解析
# ----------------------------------------------------------------------

def normalise_model(model: str | None) -> str | None:
    """把 claude-haiku-4-5-20251001 收斂成 claude-haiku-4-5。

    價格是按模型家族定的，不是按快照日期。保留後綴會逼價目表為每一個
    快照各建一列，而那些列的費率完全相同 —— 多出來的只有對不上的風險。
    """
    if not model:
        return model
    return re.sub(r"-\d{8}$", "", model)


def new_bucket() -> dict:
    return {
        "tokens": dict.fromkeys(TOKEN_KEYS, 0),
        "requests": 0, "prompts": 0, "errors": 0,
        "model": None, "effort": None,
        # 這次累積期間讀過／寫過哪些議題——各自最多一張（見 note_issue）。
        "issues_read": set(), "issues_write": set(),
        # 這段累積量落在哪一天。取自紀錄本身的時間戳，不是執行採集器的
        # 當天：補跑三天前的資料不可以全部記成今天（#27090 驗收第一組）。
        "date": None,
    }


def usage_fields(bucket: dict) -> dict:
    """bucket 裡兩段結算路徑（journal／每日台帳）共用的那一份。"""
    return {
        "tokens": dict(bucket["tokens"]),
        "requests": bucket["requests"], "prompts": bucket["prompts"], "errors": bucket["errors"],
        "model": bucket["model"], "effort": bucket["effort"],
    }


def usage_is_zero(usage: dict) -> bool:
    """四個計價欄位全為 0 的 usage。

    同一個 requestId 會拆成多行寫入，各行重複同一份完整 usage；偶爾尾端多一行
    全 0 的佔位（#27248：實測 34,802 個多行 requestId 裡有 8 個）。這種行不是
    「較小的用量」，是沒有內容的佔位，不能拿來蓋掉前面的真實數字。
    """
    return not any(usage.get(k) for k in
                   ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


def add_usage(bucket: dict, usage: dict, model, effort) -> None:
    cc = usage.get("cache_creation") or {}
    w1h = cc.get("ephemeral_1h_input_tokens", 0)
    w5m = cc.get("ephemeral_5m_input_tokens", 0)
    if not (w1h or w5m):
        # 舊紀錄沒有細分。全算 5 分鐘是保守的選擇：它的單價較低，寧可
        # 少報也不要憑空多報一筆沒有依據的 1 小時寫入。
        w5m = usage.get("cache_creation_input_tokens", 0)
    t = bucket["tokens"]
    t["input"] += usage.get("input_tokens", 0)
    t["output"] += usage.get("output_tokens", 0)
    t["cache_read"] += usage.get("cache_read_input_tokens", 0)
    t["cache_write_5m"] += w5m
    t["cache_write_1h"] += w1h
    bucket["requests"] += 1
    # 一段區間可能跨模型（中途換模型）。留最後一個：它是這段工作收尾時
    # 實際在用的那個，也是計價時最接近事實的選擇。
    if model:
        bucket["model"] = normalise_model(model)
    if effort:
        bucket["effort"] = effort


def is_empty(bucket: dict) -> bool:
    return bucket["requests"] == 0 and not any(bucket["tokens"].values())


def coerce_issue_id(raw) -> int | None:
    if raw is None:
        return None
    try:
        return int(str(raw).strip())
    except ValueError:
        return None


def date_of(ts) -> str | None:
    return ts[:10] if isinstance(ts, str) and len(ts) >= 10 else None


def finalize_chunk(bucket: dict) -> dict | None:
    """把目前累積的量結算成一筆「每日台帳」候選列。

    沒有內容或沒有日期就回 None——沒有東西可以送。歸屬依正面證據優先：
    寫過的議題比讀過的議題優先；兩者都沒有就是「無議題」。每個 bucket
    在結算當下最多只會記到一張議題（見 note_issue 的換題即結算），
    所以這裡不需要處理「多張議題選哪張」——那個決定在換題的當下就做完了。
    """
    if is_empty(bucket) or bucket["date"] is None:
        return None
    if bucket["issues_write"]:
        attribution, issue_id = "write", next(iter(bucket["issues_write"]))
    elif bucket["issues_read"]:
        attribution, issue_id = "read", next(iter(bucket["issues_read"]))
    else:
        attribution, issue_id = "none", None
    return {"date": bucket["date"], "attribution": attribution, "issue_id": issue_id,
            **usage_fields(bucket)}


def note_issue(bucket: dict, issue_id: int, kind: str, day_chunks: list[dict]) -> dict:
    """記下這次呼叫touch 到的議題；換了一張不同的議題時，先把目前累積的量
    結算掉，再開始記新的一張。

    這是 #27090 驗收第三組「讀過多張議題不可以任選一張」的實作方式：
    不是事後在一段混雜的用量裡挑一張，而是在「即將混雜」的那一刻就把
    界線畫下去——切開之後的兩段各自最多只認得一張議題，沒有真的被
    混在一起過的用量，也就不需要事後拆分或估計比例。
    """
    existing = bucket["issues_write"] | bucket["issues_read"]
    if existing and issue_id not in existing:
        chunk = finalize_chunk(bucket)
        if chunk is not None:
            day_chunks.append(chunk)
        carried_date = bucket["date"]
        bucket = new_bucket()
        bucket["date"] = carried_date
    (bucket["issues_write"] if kind == "write" else bucket["issues_read"]).add(issue_id)
    return bucket


def parse_transcript(path: Path, api_matches: dict[str, list[dict]] | None = None
                     ) -> tuple[list[dict], dict | None, str | None, list[dict]]:
    """回傳（已歸屬的區間, 尾端未歸屬的殘餘, session_id, 每日台帳候選列）。

    演算法是「上一次結算到這一次之間」的累積差，但結算的時機有三種：

    1. 遇到帶 journal 編號的 MCP 寫入回應——結算進 segments（沿用既有的
       每則 journal 一份用量的路徑，未改變）。
    2. 遇到沒有 journal 可掛、但確實是一次寫入的回應（issue_id 有值、
       journal_id 是 null——多半是 create_issue，也可能是 Redmine 無法
       確定是哪一則 journal 的更新）——結算進 day_chunks，歸屬為 write。
    3. 換了一張不同的議題，或跨過日期邊界——結算進 day_chunks，歸屬依
       note_issue／finalize_chunk 的規則決定。

    leftover 維持舊有形狀（供 --pending 一次性帶出目前開著的那一段），
    day_chunks 是新增的，包含檔案掃描到最後那一段還沒結算的內容——
    每日台帳本來就是 upsert，把還在累積中的當日總量也送出去是對的。

    4.1.7（#27248）：一則訊息含多個 content block 時會拆成多行寫入，每行
    都帶完整的 usage——舊版在「看到 usage 就立刻加進 bucket」，但同一回合
    (同一個 requestId) 的 tool_use 有時出現在比 usage 更晚的那一行。這樣一
    來，「這一則自己的 usage 先加進 bucket，這一則的 tool_use 才觸發換題」
    的順序就反過來了：換題判定看到的 bucket 裡，已經混進了這一回合自己的
    用量，於是這筆用量被换题邏輯回頭算給「換題之前」的那張議題，不是這次
    真正要寫入的這張——查 "#27236":https://redmine.nineder.com/issues/27236
    journal 179691 等多筆「origin=mcp 卻查無任何嘗試」的案例，實測到的正是
    這個機制，不是 hook 沒觸發（見 "#27248":https://redmine.nineder.com/issues/27248）。
    改法：usage 先記在 pending_usage，不立刻加進 bucket；等確定這一整個
    requestId 的 tool_use（連帶它們觸發的換題判定）都套用完了——也就是遇到
    下一個不同的 requestId、或不是 assistant 的紀錄——才真的落地。同一回合
    內連續多個 tool_use 各自换题（例如 create_issue_relation 一次碰兩張
    議題）的既有行為不受影響，因為用量本來就是等换题判定全部跑完才加總，
    落在「這回合最後換到的那張」議題上，跟舊版對多議題單回合的處理一致。

    4.1.9（#27248 上線後在真實資料上實測抓到的回歸）：上面「遇到不是
    assistant 的紀錄就落地」這條規則，遇到「一回合連續發出兩次工具呼叫、
    第一次的 tool_result 先回來、隔了一則使用者紀錄後同一個 requestId 才
    出現第二次」這種形狀時會出包——第一次落地把這回合的 usage 加進 bucket
    是對的（不這樣做就會重蹈 4.1.7 要修的那個覆轍），但同一個 requestId
    稍後再出現時，舊寫法沒有任何記憶說「這段已經落地過」，於是又把同一份
    usage 當成新回合再排一次、重複計算——實測在一份真實逐字稿上抓到整整
    多算一次的請求。改法：帶回舊版原本就有的 seen_requests 全域集合，只
    決定「這個 requestId 可不可以被排進 pending_usage」，跟「什麼時候把
    pending_usage 落地」完全分開——落地的時機仍然是上面 4.1.7 那套規則，
    但同一個 requestId 一旦排過一次，之後不管再出現幾次都不會重新排。
    """
    pending_tool: dict[str, str] = {}   # tool_use_id -> 工具名
    api_matches = api_matches or {}
    # Bash 呼叫裡伺服器確認寫入過的那些（#28065）。key 是 tool_use_id；內容由
    # match_api_writes 事先算好——解析器本身不連網。
    pending_api: set[str] = set()
    # 已經呼叫、但回應還沒出現在檔案裡的寫入（#27562）。檔案掃到尾端時若還有，
    # 代表正好掃在一次寫入進行中。
    inflight_writes: set[str] = set()
    # 在途寫入各自是哪一個回合（requestId）發出的。同一回合平行發出的多個工具呼叫
    # 要視為同一批（#27562 第三條路徑），不能因為它們指名不同議題就在中間切開。
    inflight_write_rid: dict[str, str | None] = {}
    seen_requests: set[str] = set()     # 哪些 requestId 已經排進過 pending_usage，防止重複計算
    segments: list[dict] = []
    day_chunks: list[dict] = []
    bucket = new_bucket()
    session_id: str | None = None
    pending_usage: dict | None = None   # 還沒落地的這一回合 usage（見上）
    pending_rid: str | None = None

    def flush_usage() -> None:
        nonlocal bucket, pending_usage, pending_rid
        if pending_usage is not None:
            add_usage(bucket, pending_usage["usage"], pending_usage["model"], pending_usage["effort"])
        pending_usage = None
        pending_rid = None

    with path.open(errors="replace") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            session_id = rec.get("sessionId") or session_id

            kind = rec.get("type")
            rid = rec.get("requestId")
            if kind != "assistant" or rid != pending_rid:
                # 換了一個新回合（requestId 不同），或不是 assistant 紀錄：
                # 上一回合不會再有更晚的 tool_use 回頭改變它該歸屬哪張議題，
                # 這裡才是真正安全可以落地的時機。
                flush_usage()

            d = date_of(rec.get("timestamp"))
            if d is not None:
                if bucket["date"] is None:
                    bucket["date"] = d
                elif d != bucket["date"]:
                    chunk = finalize_chunk(bucket)
                    if chunk is not None:
                        day_chunks.append(chunk)
                    bucket = new_bucket()
                    bucket["date"] = d

            msg = rec.get("message") or {}

            if kind == "assistant":
                # 這一則的工具呼叫先記：換題要切的是「換題之前」累積的量，
                # 不能連這一回合自己的用量都算進舊的那張議題——不然新議題的
                # 第一則請求，用量會被記到舊議題上（這一則自己的 usage 要等
                # 上面 flush_usage 判定「這回合結束」才真的加，見本函式開頭
                # 4.1.7 的說明）。
                for blk in msg.get("content") or []:
                    if not (isinstance(blk, dict) and blk.get("type") == "tool_use"):
                        continue
                    name = str(blk.get("name", ""))
                    if blk.get("id") in api_matches and name in FOREIGN_TOOLS:
                        pending_api.add(blk["id"])
                        continue
                    if not name.startswith(MCP_PREFIX):
                        continue
                    pending_tool[blk["id"]] = name
                    short = name[len(MCP_PREFIX):]
                    inp = blk.get("input") or {}
                    # 同一回合已經有寫入在途（#27562 第三條路徑）：這一批平行呼叫要當成一件
                    # 事。PreToolUse hook 在第一個呼叫發出時只看得到第一個 tool_use，會把整段
                    # 累積用量掛給它的 journal；解析器若在後面的 tool_use 就因「換題」把這段
                    # 結算進台帳，那段用量就同時記在 journal 與台帳兩處。所以這一批裡後出現的
                    # 呼叫不在 tool_use 階段換題，議題歸屬改由各自 tool_result 的 write_ledger
                    # 決定（沿用只有第一則 journal 承載用量的不對稱規則）。
                    same_batch = bool(rid) and rid in inflight_write_rid.values()
                    if short in READ_ISSUE_TOOLS:
                        iid = coerce_issue_id(inp.get(READ_ISSUE_TOOLS[short]))
                        if iid is not None and not same_batch:
                            bucket = note_issue(bucket, iid, "read", day_chunks)
                    elif short in WRITE_ISSUE_TOOLS:
                        for field in WRITE_ISSUE_TOOLS[short]:
                            iid = coerce_issue_id(inp.get(field))
                            if iid is not None:
                                if not same_batch:
                                    bucket = note_issue(bucket, iid, "write", day_chunks)
                                inflight_writes.add(blk["id"])
                                inflight_write_rid[blk["id"]] = rid

                usage = msg.get("usage") or {}
                if rid and usage and not usage_is_zero(usage) and (rid == pending_rid or rid not in seen_requests):
                    # 同一回合還沒落地（rid == pending_rid）就繼續覆蓋，理論上是同一份
                    # 數字；已經落地過的 requestId（見上面 4.1.9 的說明）不重新排。
                    seen_requests.add(rid)
                    pending_usage = {"usage": usage, "model": msg.get("model"), "effort": rec.get("effort")}
                    pending_rid = rid

            elif kind == "user":
                content = msg.get("content")
                if isinstance(content, str) and not rec.get("isMeta"):
                    bucket["prompts"] += 1
                    continue
                if not isinstance(content, list):
                    continue
                for blk in content:
                    if not isinstance(blk, dict) or blk.get("type") != "tool_result":
                        continue
                    inflight_writes.discard(blk.get("tool_use_id"))
                    inflight_write_rid.pop(blk.get("tool_use_id"), None)
                    if blk.get("is_error"):
                        bucket["errors"] += 1
                    if blk.get("tool_use_id") in pending_api:
                        # 直接打 REST API 的寫入（#28065）。伺服器紀錄說這段 Bash 呼叫
                        # 期間本人寫了這幾列，比照 MCP 寫入的不對稱規則：累積用量掛給
                        # 第一列，其餘列只標來源、不帶用量（bucket 已歸零）。
                        for row in api_matches[blk["tool_use_id"]]:
                            bucket = note_issue(bucket, row["issue_id"], "write", day_chunks)
                            if not is_empty(bucket):
                                segments.append({"journal_id": row["journal_id"], "issue_id": row["issue_id"],
                                                  "date": bucket["date"], "api": True, **usage_fields(bucket)})
                            carried_date = bucket["date"]
                            bucket = new_bucket()
                            bucket["date"] = carried_date
                        continue
                    for entry in write_ledger_entries(blk, pending_tool):
                        bucket = note_issue(bucket, entry["issue_id"], "write", day_chunks)
                        jid = entry["journal_id"]
                        if pending_tool.get(blk.get("tool_use_id")) == EDIT_NOTE_TOOL:
                            # 修改既有 note（#27641）：伺服器確認寫入了（回應帶
                            # write_ledger），這一段用量就算結算掉，bucket 歸零。
                            # 但不送進 segments——journal 那一列的用量是「寫那則
                            # note 花了多少」，已定案，不能被修改的用量填上或蓋掉；
                            # 也不送進台帳——修改有明確的 journal 掛載點，正面證據
                            # 只在即時 hook 夾帶的那一份，補送第二份會重複計帳。
                            #
                            # 被拒絕的修改（403／404／410／422）回應沒有
                            # write_ledger，根本走不到這裡，那一段留在 bucket 裡，
                            # 下一次寫入照常帶出：不遺失，也不重複（驗收第四組）。
                            carried_date = bucket["date"]
                            bucket = new_bucket()
                            bucket["date"] = carried_date
                            continue
                        if jid is not None:
                            if not is_empty(bucket):
                                # date 不是伺服器需要的欄位（payload_for 不會
                                # 送出它），只給呼叫端自己用——Redmine #27260
                                # 的 Reset 機制要知道「這則 journal 對應哪一天」
                                # 才能判斷這個範圍要不要忽略本地既有的去重紀錄。
                                segments.append({"journal_id": jid, "date": bucket["date"],
                                                  **usage_fields(bucket)})
                            carried_date = bucket["date"]
                            bucket = new_bucket()
                            bucket["date"] = carried_date
                        else:
                            # 確實寫入過，但沒有 journal 可掛（多半是 create_issue）。
                            # 這是有正面證據的歸屬，送進每日台帳而不是留著等下一次
                            # MCP 寫入把它糊在不相干的那一則上（#27090 驗收第五組）。
                            #
                            # 例外：create_issue 的這一段不送（#27562）。它的用量
                            # 由議題建立事件那一列負責——即時 hook 在建立當下帶上
                            # 一次，批次校正（parse_creation_events／#27163）對每一
                            # 次 create_issue 又 DELETE＋POST 覆蓋一次。這裡若再送
                            # 一份 write 分塊，同一段用量就同時在 issue_provenances
                            # 與 ai_daily_usages 各記一次，違反兩表互斥（#27067 驗收
                            # 第九組）。區間照樣要結算、bucket 照樣要歸零，否則這段
                            # 用量會滾進下一個區間被算兩次，只是不放進 day_chunks。
                            chunk = finalize_chunk(bucket)
                            owned_by_creation_row = pending_tool.get(blk.get("tool_use_id")) == CREATE_ISSUE_TOOL
                            if chunk is not None and not owned_by_creation_row:
                                day_chunks.append(chunk)
                            carried_date = bucket["date"]
                            bucket = new_bucket()
                            bucket["date"] = carried_date

    flush_usage()  # 檔案掃到底，最後一回合的 usage 也要落地，不能留在 pending 裡消失。
    leftover = None if is_empty(bucket) else usage_fields(bucket)
    tail_chunk = finalize_chunk(bucket)
    if tail_chunk is not None and tail_chunk["attribution"] == "write" and inflight_writes:
        # 掃在一次寫入進行中（#27562）：這一段馬上就會因為回應帶回 journal 編號而
        # 變成那則 journal 的用量。現在送成台帳的 write 分塊，之後它就同時存在於
        # 兩張表，而且之後的掃描不會再產生這個分塊，伺服器上那一列沒有人會撤回。
        # 先不送，等回應出現的下一次掃描自然會把它算對。檔案太久沒動則視為那次
        # 寫入不會有結果（對話中斷），照舊記下。
        try:
            idle = time.time() - path.stat().st_mtime
        except OSError:
            idle = INFLIGHT_WRITE_GRACE_SECONDS + 1
        if idle < INFLIGHT_WRITE_GRACE_SECONDS:
            tail_chunk = None
    if tail_chunk is not None:
        day_chunks.append(tail_chunk)
    return segments, leftover, session_id, day_chunks


def write_ledger_entries(block: dict, pending_tool: dict) -> list[dict]:
    """MCP 寫入回應裡的 write_ledger，解析成 [{issue_id, journal_id}, ...]。

    可能是單一物件（update_issue／create_issue／delete_issue 的形狀），也
    可能是陣列（create_issue_relation 一次在兩張議題上都留下痕跡）。伺服器
    有時無法確定是哪一則 journal（它靠寫入前後比對），那時 journal_id 為
    null——那是「無法確定」，不是零。非物件、非陣列、缺 issue_id，或整段
    不是合法 JSON，一律回傳空列表——沒有可靠證據就當作沒有，而不是猜。
    """
    if block.get("tool_use_id") not in pending_tool:
        return []
    content = block.get("content")
    if isinstance(content, list):
        text = next((c.get("text", "") for c in content
                     if isinstance(c, dict) and c.get("type") == "text"), "")
    else:
        text = content if isinstance(content, str) else ""
    if "write_ledger" not in text:
        return []
    try:
        parsed = json.loads(text)
    except ValueError:
        return []
    if not isinstance(parsed, dict):
        return []
    ledger = parsed.get("write_ledger")
    if isinstance(ledger, dict):
        raw_entries = [ledger]
    elif isinstance(ledger, list):
        raw_entries = ledger
    else:
        return []

    entries = []
    for e in raw_entries:
        if not isinstance(e, dict):
            continue
        issue_id = coerce_issue_id(e.get("issue_id"))
        if issue_id is None:
            continue
        jid = e.get("journal_id")
        try:
            jid = int(jid) if jid is not None else None
        except (TypeError, ValueError):
            jid = None
        entries.append({"issue_id": issue_id, "journal_id": jid})
    return entries


def journal_id_of(block: dict, pending_tool: dict) -> int | None:
    """向下相容用：只要第一筆 write_ledger 項目的 journal 編號。"""
    entries = write_ledger_entries(block, pending_tool)
    return entries[0]["journal_id"] if entries else None


# ----------------------------------------------------------------------
# 直接打 REST API 的寫入（#28065）
#
# 用量進 Redmine 本來只有兩條路，兩條都只認 MCP 工具呼叫。curl／python／node 寫入
# 的 journal 從 Bash 工具呼叫裡看不出來——不靠解析指令字串猜（參數、腳本內容、
# 程式都可能寫入，逐一解析不可靠），改以伺服器紀錄為準：每一次 API 寫入伺服器當下
# 就記了時間（GET /issue_provenance/api_writes），採集器拿每一次 Bash 呼叫的
# 起訖時間去對。對得到才歸屬；對不到維持原本行為；對到不只一個就整列放棄。
# ----------------------------------------------------------------------

def epoch_of(ts) -> float | None:
    if not isinstance(ts, str):
        return None
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


_FOREIGN_USE_RE = re.compile(r'"name"\s*:\s*"(?:%s)"' % "|".join(map(re.escape, FOREIGN_TOOLS)))


def scan_foreign_calls(path: Path, since: float | None = None) -> list[dict]:
    """檔案裡每一次 Bash 呼叫的區間：[{"id", "session", "start", "end"}, ...]（epoch 秒）。

    start 取 tool_use 那一行的時間戳、end 取對應 tool_result 那一行的。沒有回應的
    （對話中斷）不算——沒有結尾就沒有區間。只做字串預篩再解析，不重跑整套歸屬。
    """
    open_calls: dict[str, tuple[float, str | None]] = {}
    out: list[dict] = []
    try:
        fh = path.open(errors="replace")
    except OSError:
        return out
    with fh:
        for line in fh:
            if '"tool_use"' not in line and '"tool_result"' not in line:
                continue
            is_use = bool(_FOREIGN_USE_RE.search(line)) and '"tool_use"' in line
            if not is_use and not open_calls:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            ts = epoch_of(rec.get("timestamp"))
            content = (rec.get("message") or {}).get("content")
            if ts is None or not isinstance(content, list):
                continue
            kind = rec.get("type")
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                if kind == "assistant" and blk.get("type") == "tool_use" and blk.get("name") in FOREIGN_TOOLS:
                    open_calls[blk["id"]] = (ts, rec.get("sessionId"))
                elif kind == "user" and blk.get("type") == "tool_result" and blk.get("tool_use_id") in open_calls:
                    start, session = open_calls.pop(blk["tool_use_id"])
                    if since is None or ts >= since:
                        out.append({"id": blk["tool_use_id"], "session": session, "start": start, "end": ts})
    return out


def fetch_api_writes(base: str, key: str, t_from: float, t_to: float,
                     timeout: float = 15.0) -> list[dict] | None:
    """GET /issue_provenance/api_writes，翻頁取完。失敗回 None（不是空列表）——
    「問不到」與「沒有寫入」是兩句話，呼叫端要分得出來。"""
    def iso(t: float) -> str:
        return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    rows: list[dict] = []
    after_id = 0
    while True:
        url = (f"{base}/issue_provenance/api_writes.json?from={urllib.parse.quote(iso(t_from))}"
               f"&to={urllib.parse.quote(iso(t_to))}&after_id={after_id}")
        req = urllib.request.Request(url, headers={"X-Redmine-API-Key": key, **VERSION_HEADER})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read())
        except (urllib.error.URLError, OSError, ValueError):
            return None
        page = data.get("rows")
        if not isinstance(page, list):
            return None
        rows.extend(page)
        if not data.get("more") or not page:
            return rows
        after_id = page[-1]["id"]


def match_api_writes(intervals: list[dict], rows: list[dict]) -> tuple[dict[str, list[dict]], dict]:
    """把伺服器回的 API 寫入列分配給 Bash 呼叫區間。回傳（tool_use_id -> 列, 統計）。

    規則（#28065 交接 note 第四節）：
    * 區間兩端留容許值（API_WINDOW_BEFORE／AFTER），本機與伺服器時鐘不會一致。
    * 一列同時落在兩個以上的區間（同時開兩個 session、或同一回合平行發出的兩個
      Bash）：整列跳過、維持原狀，計入 ambiguous。這裡不猜是哪一個。
    * 一列已經記過用量、而且記的不是這個區間所屬的 session：那是別人的帳，跳過
      （foreign_measured）。是自己這個 session 記的就照樣算進來，讓重跑得到跟
      第一次一樣的結果——不然第二次執行時伺服器不再把它當「沒量到」，這段用量
      會回頭落進每日台帳、同一段算兩次。
    * 沒有任何區間涵蓋的列（排程、cron、沒有 Claude 參與的腳本）自然不歸屬。
    """
    import bisect
    timed = []
    for r in rows:
        t = epoch_of(r.get("created_at"))
        if t is not None and r.get("issue_id") is not None:
            timed.append((t, r["id"], r))
    timed.sort(key=lambda x: (x[0], x[1]))
    times = [x[0] for x in timed]

    def candidates(before: float, after: float) -> dict[int, list[dict]]:
        found: dict[int, list[dict]] = {}
        for iv in intervals:
            lo = bisect.bisect_left(times, iv["start"] - before)
            hi = bisect.bisect_right(times, iv["end"] + after)
            for i in range(lo, hi):
                found.setdefault(timed[i][1], []).append(iv)
        return found

    # 兩層窗口：先用窄的（實測自己的 PUT 寫入落在 tool_use 前 0.6 秒到 tool_result 之間），
    # 窄窗口恰好一個區間就採用；窄窗口沒有任何區間才放寬到容許值。不然連續快速打好幾次
    # API 時，後一次的寫入會落進前一次區間的寬鬆尾巴，變成「兩個區間都涵蓋」而被誤判歧義。
    strict = candidates(API_STRICT_BEFORE, API_STRICT_AFTER)
    loose = candidates(API_WINDOW_BEFORE, API_WINDOW_AFTER)
    claims = {rid: (strict[rid] if rid in strict else loose[rid]) for rid in loose}

    matches: dict[str, list[dict]] = {}
    stats = {"rows": len(rows), "intervals": len(intervals), "matched": 0,
             "ambiguous": 0, "foreign_measured": 0, "unclaimed": 0}
    for t, rid, row in timed:
        ivs = claims.get(rid)
        if not ivs:
            stats["unclaimed"] += 1
            continue
        if len(ivs) > 1:
            stats["ambiguous"] += 1
            continue
        iv = ivs[0]
        if row.get("measured") and row.get("ai_session") != iv["session"]:
            stats["foreign_measured"] += 1
            continue
        matches.setdefault(iv["id"], []).append(row)
        stats["matched"] += 1
    for lst in matches.values():
        lst.sort(key=lambda r: (epoch_of(r["created_at"]) or 0, r["id"]))
    return matches, stats


def resolve_api_matches(target_paths: list[Path], all_files: list[Path], base: str, key: str,
                        since: float | None = None, timeout: float = 15.0
                        ) -> tuple[dict[str, list[dict]], dict, set[str]]:
    """要掃描的檔案裡，哪些 Bash 呼叫對得到伺服器記的 API 寫入。

    回傳（matches, 統計, 沒能解決的檔案路徑）。查詢失敗時 matches 為空、
    沒能解決的檔案＝有任何 Bash 區間的那些——呼叫端據此不記「掃描過了」，
    下一次再試，而不是把這次沒對成當成最終結果。

    歧義要跨檔案判斷，所以另外掃「修改時間不早於最早區間」的其他檔案：更早
    就停止更新的檔案不可能含有更晚的區間。
    """
    target_set = {str(p) for p in target_paths}
    per_path: dict[str, list[dict]] = {}
    for p in target_paths:
        ivs = scan_foreign_calls(p, since)
        if ivs:
            per_path[str(p)] = ivs
    stats = {"ok": True, "rows": 0, "intervals": 0, "matched": 0, "ambiguous": 0,
             "foreign_measured": 0, "unclaimed": 0}
    if not per_path:
        return {}, stats, set()

    own = [iv for ivs in per_path.values() for iv in ivs]
    earliest = min(iv["start"] for iv in own) - API_WINDOW_BEFORE
    latest = max(iv["end"] for iv in own) + API_WINDOW_AFTER
    others: list[dict] = []
    for p in all_files:
        if str(p) in target_set:
            continue
        try:
            if p.stat().st_mtime < earliest:
                continue
        except OSError:
            continue
        others.extend(scan_foreign_calls(p, earliest))
    intervals = own + others

    rows = fetch_api_writes(base, key, earliest, latest, timeout)
    if rows is None:
        stats["ok"] = False
        stats["intervals"] = len(own)
        return {}, stats, set(per_path)
    matches, m = match_api_writes(intervals, rows)
    stats.update(m)
    own_ids = {iv["id"] for iv in own}
    return {k: v for k, v in matches.items() if k in own_ids}, stats, set()


# ----------------------------------------------------------------------
# 批次建立子票的回溯校正（#27163）
#
# 只在這裡結算：即時 hook（ai_usage_inline.py）與上面 parse_transcript 的
# day_chunks，一遇到讀寫其他議題就切一段——那是給「單張議題」的即時歸因用
# 的，套在「一次連續建立好幾張子票」上會把中途讀参照票的量另外記走一份，
# 跟每日台帳的 read 歸因重複計費。這裡的规則不同（2026-09-17 定案）：
# 中途讀寫的任何議題，token 一律留在累積池裡，只在遇到下一次 create_issue
# 時才結算一段——這才是「這批子票花了多少」該有的量。
# ----------------------------------------------------------------------

def parse_creation_events(path: Path) -> tuple[list[dict], str | None]:
    """單一 session 內，依序取出每一次 create_issue 呼叫的累積用量與 parent_id。

    parent_id 取自呼叫當下的參數（不是事後補的 relates）——建立子票時，
    母票多半已經在同一批裡建好，parent_id 當下就填得出來，不必等事後補
    關聯才能判斷樹狀關係。回傳的每一筆事件都帶著「上一次 create_issue（或
    session 開頭）到這一次之間」累積的全部用量，不管中途穿插了什麼。
    """
    events: list[dict] = []
    pending_tool: dict[str, str] = {}
    pending_input: dict[str, dict] = {}
    seen_requests: set[str] = set()
    bucket = new_bucket()
    session_id: str | None = None

    with path.open(errors="replace") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            session_id = rec.get("sessionId") or session_id

            d = date_of(rec.get("timestamp"))
            if d is not None and bucket["date"] is None:
                bucket["date"] = d

            kind = rec.get("type")
            msg = rec.get("message") or {}

            if kind == "assistant":
                for blk in msg.get("content") or []:
                    if not (isinstance(blk, dict) and blk.get("type") == "tool_use"):
                        continue
                    name = str(blk.get("name", ""))
                    pending_tool[blk["id"]] = name
                    if name == CREATE_ISSUE_TOOL:
                        pending_input[blk["id"]] = blk.get("input") or {}

                rid = rec.get("requestId")
                usage = msg.get("usage") or {}
                if rid and usage and not usage_is_zero(usage) and rid not in seen_requests:
                    seen_requests.add(rid)
                    add_usage(bucket, usage, msg.get("model"), rec.get("effort"))

            elif kind == "user":
                content = msg.get("content")
                if not isinstance(content, list):
                    continue
                for blk in content:
                    if not isinstance(blk, dict) or blk.get("type") != "tool_result":
                        continue
                    tool_use_id = blk.get("tool_use_id")
                    if pending_tool.get(tool_use_id) != CREATE_ISSUE_TOOL:
                        continue
                    for entry in write_ledger_entries(blk, pending_tool):
                        if entry["journal_id"] is not None:
                            continue  # 不是这支函式管的形狀（create_issue 一律沒有 journal）
                        events.append({
                            "issue_id": entry["issue_id"],
                            # MCP 工具參數叫 parent_issue_id，不是 parent_id
                            # （create_issue schema：parent_issue_id 建子票）。
                            "parent_id": coerce_issue_id(
                                (pending_input.get(tool_use_id) or {}).get("parent_issue_id")),
                            **usage_fields(bucket),
                        })
                        carried_date = bucket["date"]
                        bucket = new_bucket()
                        bucket["date"] = carried_date

    return events, session_id


def build_creation_tree(events: list[dict]) -> dict[int, dict]:
    """依 events 的 parent_id 建父子關係，只認同一批裡的邊。

    parent_id 指到批次外的議題（母票是早就存在的舊票，不是這次連著建的）
    視同這個節點在這批次裡沒有母票——它在這批次裡自己就是一個根，不是孤兒，
    也不會因為找不到母票而被排除在校正範圍外。
    """
    by_id = {e["issue_id"]: dict(e, children=[]) for e in events}
    for e in events:
        pid = e["parent_id"]
        if pid is not None and pid in by_id and pid != e["issue_id"]:
            by_id[pid]["children"].append(e["issue_id"])
    return by_id


def _height(issue_id: int, by_id: dict, cache: dict[int, int]) -> int:
    if issue_id in cache:
        return cache[issue_id]
    children = by_id[issue_id]["children"]
    h = 0 if not children else 1 + max(_height(c, by_id, cache) for c in children)
    cache[issue_id] = h
    return h


def split_evenly(members: list[dict], count: int) -> list[dict]:
    """把 members 的用量加總，均分成 count 份，整數不留餘數。

    除不盡時前面幾份多拿 1（哪一份拿到不重要——反正這一層本來就是均分，
    不嘗試分出每一張的精確份額），確保加總起來剛好等於總量，不會因為
    整數除法讓校正後的總量比校正前少一點。
    """
    total_tokens = {k: sum(m["tokens"][k] for m in members) for k in TOKEN_KEYS}
    totals = {
        "requests": sum(m["requests"] for m in members),
        "prompts": sum(m["prompts"] for m in members),
        "errors": sum(m["errors"] for m in members),
    }
    model = next((m["model"] for m in reversed(members) if m.get("model")), None)
    effort = next((m["effort"] for m in reversed(members) if m.get("effort")), None)

    def distribute(total: int) -> list[int]:
        base, rem = divmod(total, count)
        return [base + (1 if i < rem else 0) for i in range(count)]

    token_shares = {k: distribute(v) for k, v in total_tokens.items()}
    other_shares = {k: distribute(v) for k, v in totals.items()}

    return [
        {"tokens": {k: token_shares[k][i] for k in TOKEN_KEYS},
         **{k: other_shares[k][i] for k in other_shares},
         "model": model, "effort": effort}
        for i in range(count)
    ]


def compute_batch_correction(events: list[dict]) -> dict[int, dict]:
    """#27163 定案演算法：葉節點用序列差值，往上每一層均分剩下的池子。

    葉節點（這批裡自己沒有子票的）直接拿它自己那段序列差值——events 裡
    每一筆本來就是「上一次 create_issue 到這一次」的原始累積量。再往上每
    一層，不嘗試切出每一張母票各自精確的視窗（建立順序可能交錯，切不出
    乾淨的邊界）：同一層的所有票，不論屬於哪一棵子樹，直接把「這些票自己
    那段原始序列差值」（by_id[iid] 裡還沒被下面層級動過的原始值）合併、
    均分。之所以不必再另外減去底下各層的加總——描述裡「這一層的累積減去
    底下所有層級」——是因為底下各層的份額，本來就是從它們自己那段原始序列
    差值切出來的，從沒進過這一層節點自己的原始序列差值裡；兩邊本來就沒有
    重疊，不需要真的做一次減法。
    """
    by_id = build_creation_tree(events)
    height_cache: dict[int, int] = {}
    heights = {iid: _height(iid, by_id, height_cache) for iid in by_id}
    max_h = max(heights.values(), default=-1)

    final: dict[int, dict] = {}
    for h in range(max_h + 1):
        ids = [iid for iid in by_id if heights[iid] == h]
        if not ids:
            continue
        if h == 0:
            for iid in ids:
                e = by_id[iid]
                final[iid] = {"tokens": dict(e["tokens"]), "requests": e["requests"],
                               "prompts": e["prompts"], "errors": e["errors"],
                               "model": e["model"], "effort": e["effort"]}
        else:
            shares = split_evenly([by_id[iid] for iid in ids], len(ids))
            for iid, share in zip(ids, shares):
                final[iid] = share
    return final


def fetch_resets(base: str, key: str, since: str | None, timeout: float = 15.0) -> list[dict]:
    """查伺服器端「自己上次檢查之後，有沒有任何範圍被 Server 端 Reset 過」
    （GET /issue_provenance/resets，Redmine #27260）。

    回傳 [{"range_from":, "range_to":, "reset_at":}, ...]；哪些本機檔案的
    哪些日期跟這些範圍重疊，交給呼叫端（見 _scan_and_send）自己判斷——這裡
    只負責問到「發生過哪些 Reset」。

    查詢本身失敗（網路、伺服器一時的問題）不讓整次執行中止：問不到跟「還
    沒問到有 Reset」對這次掃描的影響相同——維持原本的去重行為，下次執行
    再問一次，不會漏掉；服務中斷也不該讓日常的採集跟著停擺。
    """
    global RESETS_AUTH
    RESETS_AUTH = None
    url = f"{base}/issue_provenance/resets.json"
    if since:
        url += f"?since={urllib.parse.quote(since)}"
    req = urllib.request.Request(url, headers={"X-Redmine-API-Key": key, **VERSION_HEADER})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        # 401／403：金鑰被拒。回傳值照舊是 []（不讓這次執行中止），但要記下來——
        # 這個端點每次執行都會呼叫，是最可靠的「金鑰還能不能用」探針。
        if exc.code in (401, 403):
            RESETS_AUTH = exc.code
        return []
    except (urllib.error.URLError, OSError, ValueError):
        return []
    RESETS_AUTH = 0
    resets = data.get("resets")
    return resets if isinstance(resets, list) else []


def days_in_range(range_from: str, range_to: str) -> set[str]:
    """range_from～range_to（含端點，YYYY-MM-DD）展開成逐日的 ISO 字串集合。

    用集合而不是直接比較區間邊界，是因為呼叫端要拿它跟 chunk["date"]／
    segment["date"] 這種單一天的字串直接做 in 判斷——來自不同 Reset 範圍的
    日期集合本來就該先聯集起來，用集合最自然。
    """
    start = dt.date.fromisoformat(range_from)
    end = dt.date.fromisoformat(range_to)
    days: set[str] = set()
    d = start
    while d <= end:
        days.add(d.isoformat())
        d += dt.timedelta(days=1)
    return days


def delete_issue_usage(base: str, key: str, issue_id: int, timeout: float = 15.0) -> dict:
    """清空這張議題「自己的」用量，校正前的第一步（見 DELETE /issue_provenance/issues/:id）。

    ``only=creation`` 是 Redmine #27236 的修正：不加這個參數時，伺服器端的
    destroy 連這張議題底下所有 journal 掛的用量列也一併清空——這支函式的目的
    從來就只是清掉「建立事件」那一列（journal_id 為 NULL），卻誤把同一張議題
    當時剛被 origin 寫入用量的 journal 列也一起清成 NULL。#27236 追出來的
    現場：三次批次校正對 #27228 送出的 DELETE，每次都在某個 journal 剛被即時
    記到用量之後幾秒內發生，清掉的兩列一列是建立事件、另一列正是那個不相干
    的 journal——之後再也沒有人補寫回去，資料庫看起來就像「查得到 409、卻是
    NULL」。加了這個參數，伺服器只動建立事件那一列，不再牽連任何 journal。
    """
    req = urllib.request.Request(
        f"{base}/issue_provenance/issues/{issue_id}.json?only=creation",
        headers={"X-Redmine-API-Key": key}, method="DELETE",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def post_issue_usage(base: str, key: str, issue_id: int, body: dict, timeout: float = 15.0) -> str:
    """回傳 'ok'、'exists'，或拋出例外——跟 post() 對 journal 的那支同一套慣例。"""
    req = urllib.request.Request(
        f"{base}/issue_provenance/issues/{issue_id}.json",
        data=json.dumps(body).encode(),
        headers={"X-Redmine-API-Key": key, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return "ok"
    except urllib.error.HTTPError as exc:
        if exc.code == 409:
            return "exists"
        raise


def apply_batch_corrections(final: dict[int, dict], session_id: str, base: str, key: str,
                             dry_run: bool, verbose: bool) -> dict:
    """對 compute_batch_correction 算出來的每一張議題做 DELETE＋POST，回傳計數。

    手動的 --correct-batch 與排程流程的自動批次校正共用這一支——兩邊唯一的
    差別是「怎麼取得 events」，送出的邏輯不重複寫兩份。

    議題已不存在（或對自己不可見）時伺服器回 404／410（#28065）：那是永遠不會
    成功的重試，記為 gone 而不是 failed。以前記成 failed，結果那個檔案永遠不被標成
    「校正過了」，之後每次執行都再送一輪、再失敗，整次 exit code 因此永遠是 1，把真正
    需要處理的失敗淹沒掉（比照 journal 那邊 410 隔離的道理，#27312）。404 也可能是
    權限（被移出專案、議題轉私有），所以計數與詳情照樣印出來，不是靜默吞掉。
    """
    corrected = skipped = failed = gone = 0
    for issue_id, usage in final.items():
        total = sum(usage["tokens"].values())
        if dry_run or verbose:
            suffix = "（dry-run，未送出）" if dry_run else ""
            print(f"  議題 #{issue_id}：{total:,} token{suffix}")
        if dry_run:
            continue
        try:
            delete_issue_usage(base, key, issue_id)
            result = post_issue_usage(base, key, issue_id, payload_for(usage, session_id))
            if result == "exists":
                skipped += 1
            else:
                corrected += 1
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 410):
                gone += 1
                if verbose:
                    print(f"  議題 #{issue_id}：已不存在或不可見（HTTP {exc.code}），略過")
            else:
                failed += 1
                if verbose:
                    print(f"  議題 #{issue_id}：失敗 {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            if verbose:
                print(f"  議題 #{issue_id}：失敗 {exc}")
    return {"corrected": corrected, "skipped": skipped, "failed": failed, "gone": gone}


def run_batch_correction(args) -> dict:
    """--correct-batch 的主流程：手動、立即校正指定的一個 session。

    範圍只到「自己剛剛建立的那批」（#27163 拍板）：讀取哪個 session 的取法
    跟 --pending 一致，不做跨人歷史回填，所以不需要 clear_ai_usage 或 admin。
    跟排程流程（_scan_and_send）不一樣的地方：這裡是使用者明確要求「現在就
    校正這個」，所以不管 state["correction_files"] 裡的 fingerprint 有沒有
    對上，一律重算重送；送完才回頭補上 fingerprint，讓下一次排程掃描不會
    為了同一批內容再白做一次 DELETE＋POST。
    """
    if args.session:
        candidates = list(PROJECTS_DIR.glob(f"*/{args.session}.jsonl"))
        if not candidates:
            print(json.dumps({"error": f"找不到工作階段 {args.session}"}, ensure_ascii=False))
            return {"exit_code": 1}
        path = candidates[0]
    else:
        files = sorted(PROJECTS_DIR.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime)
        if not files:
            print(json.dumps({"error": "找不到任何對話紀錄"}, ensure_ascii=False))
            return {"exit_code": 1}
        path = files[-1]

    events, session_id = parse_creation_events(path)
    if not events or session_id is None:
        print("這個工作階段沒有找到任何 create_issue 事件，無需校正")
        return {"exit_code": 0, "issues": 0}

    final = compute_batch_correction(events)
    # 校正要送回這個 session 當初建票的那台主機（#29136）；跨目的地的 session 不校正。
    dests, folder_dest = build_destinations(load_project_map(), args.base)
    did = DEFAULT_DEST_ID
    if folder_dest:
        parts = partition_files([path], folder_dest)
        did = next((d for d, ps in parts.items() if ps and str(path) in ps), DEFAULT_DEST_ID)
    if did == MIXED_DEST:
        print("這個 session 的 cwd 指向不同目的地，為免送錯主機，不校正")
        return {"exit_code": 1}
    dest = dests[did]
    block = dest_blocker(dest, args.dry_run)
    if block:
        print(f"[目的地 {did}] {block[1]}")
        return {"exit_code": 0 if block[0] == "no_usage_feature" else 1}
    with use_destination(dest):
        key = "" if args.dry_run else api_key()
        result = apply_batch_corrections(final, session_id, dest["base"], key, args.dry_run, args.verbose)

        print(f"session {session_id}：{len(events)} 個建立事件，{len(final)} 張議題")
        if not args.dry_run:
            print(f"已校正 {result['corrected']}，已存在略過 {result['skipped']}，"
                  f"議題已不存在或不可見 {result['gone']}，失敗 {result['failed']}")
            state = load_state()
            stat = path.stat()
            state["correction_files"][str(path)] = f"{stat.st_mtime_ns}:{stat.st_size}"
            save_state(state)
    return {"exit_code": 1 if result["failed"] else 0, "issues": len(final), **result}


# ----------------------------------------------------------------------
# 送出
# ----------------------------------------------------------------------

def payload_for(seg: dict, session_id: str) -> dict:
    return {
        "name": AI_NAME,
        "model": seg.get("model") or "unknown",
        "effort": seg.get("effort"),
        "session": session_id,
        "prompts": seg["prompts"],
        "requests": seg["requests"],
        "errors": seg["errors"],
        "tokens": seg["tokens"],
    }


def payload_for_daily(chunk: dict, session_id: str) -> dict:
    return {
        "usage_date": chunk["date"],
        "ai_session": session_id,
        "issue_id": chunk["issue_id"],
        "attribution": chunk["attribution"],
        "ai_name": AI_NAME,
        "ai_model": chunk.get("model") or "unknown",
        "ai_effort": chunk.get("effort"),
        "ai_prompts": chunk["prompts"],
        "ai_requests": chunk["requests"],
        "ai_errors": chunk["errors"],
        "tokens": chunk["tokens"],
    }


ATTRIBUTION_RANK = {"none": 0, "read": 1, "write": 2}

ZERO_FP = json.dumps([{k: 0 for k in TOKEN_KEYS}, 0, 0, 0], sort_keys=True)


def is_zero_payload(p: dict) -> bool:
    """全 0 的台帳列：覆蓋用，不是用量。真的量到的列至少有一次請求。"""
    return (p.get("ai_requests", 0) == 0 and p.get("ai_prompts", 0) == 0
            and p.get("ai_errors", 0) == 0 and not any(p["tokens"].values()))


def merge_daily_chunks(chunks: list[dict]) -> list[dict]:
    """同一份對話紀錄裡，同一天、同一張議題的多段合併成一列。

    合併鍵刻意不含歸屬（attribution）：Redmine 那張表的唯一鍵是「日期、
    使用者、session、議題」，不含歸屬。同一天同一張議題如果先讀後寫（或
    分屬當天兩段不同時段各自結算），在這裡沒合併的話會產生兩筆本機看似
    不同、但 Redmine 眼裡是同一格的列——同一批送出去就直接互撞，被 422
    整批拒絕（實測事故：780 筆的批次因此全軍覆沒，來源正是這裡）。

    歸屬合併採跟單一 bucket 結算時同一套優先序：write 蓋過 read 蓋過
    none——當天只要有一次寫入證據，就不該讓這天這張議題的紀錄退回成
    「僅憑讀取推論」。

    每日台帳是 upsert（設成最新值，不是相加），送兩筆同一組維度的資料會讓
    後一筆蓋掉前一筆——所以送出之前要先在這裡把它們加總，只送一筆。
    """
    merged: dict[tuple, dict] = {}
    order: list[tuple] = []
    for c in chunks:
        key = (c["date"], c["issue_id"])
        if key not in merged:
            merged[key] = {**c, "tokens": dict(c["tokens"])}
            order.append(key)
        else:
            m = merged[key]
            for k in TOKEN_KEYS:
                m["tokens"][k] += c["tokens"][k]
            m["requests"] += c["requests"]
            m["prompts"] += c["prompts"]
            m["errors"] += c["errors"]
            if ATTRIBUTION_RANK[c["attribution"]] > ATTRIBUTION_RANK[m["attribution"]]:
                m["attribution"] = c["attribution"]
            if c.get("model"):
                m["model"] = c["model"]
            if c.get("effort"):
                m["effort"] = c["effort"]
    return [merged[k] for k in order]


def collapse_daily_items(items: list[dict]) -> list[dict]:
    """最後一道防線：合併任何仍然撞在同一個 Redmine 維度（日期、session、
    議題）上的候選列，不管它們是從哪個檔案、哪次執行累積來的。

    merge_daily_chunks 已經在單一檔案內解決了「同一天同一張議題但歸屬
    不同」的碰撞——那是實測發生過、把整批 780 筆一次打掉的根因。這裡
    再做一層跨檔案、跨執行的保險：本機的 daily_sent 去重鍵含檔案路徑與
    歸屬，理論上兩個不同來源（不同檔案、或這次新算的跟上次沒送成功的
    pending）仍有可能湊出同一組伺服器維度。與其假設不會發生，不如在
    真的送出前再做一次防呆——合併的代價趨近於零，撞上的代價是整批
    被 422 打掉。
    """
    merged: dict[tuple, dict] = {}
    order: list[tuple] = []
    for item in items:
        p = item["payload"]
        dim = (p["usage_date"], p["ai_session"], p["issue_id"])
        if dim not in merged:
            merged[dim] = {"keys": [item["key"]], "payload": dict(p, tokens=dict(p["tokens"]))}
            order.append(dim)
        else:
            m = merged[dim]
            m["keys"].append(item["key"])
            mp, ip = m["payload"], p
            for k in TOKEN_KEYS:
                mp["tokens"][k] += ip["tokens"][k]
            mp["ai_prompts"] += ip["ai_prompts"]
            mp["ai_requests"] += ip["ai_requests"]
            mp["ai_errors"] += ip["ai_errors"]
            if ATTRIBUTION_RANK[ip["attribution"]] > ATTRIBUTION_RANK[mp["attribution"]]:
                mp["attribution"] = ip["attribution"]
            if ip.get("ai_model"):
                mp["ai_model"] = ip["ai_model"]
            if ip.get("ai_effort"):
                mp["ai_effort"] = ip["ai_effort"]

    out = []
    for dim in order:
        m = merged[dim]
        fp = json.dumps([m["payload"]["tokens"], m["payload"]["ai_requests"],
                          m["payload"]["ai_prompts"], m["payload"]["ai_errors"]],
                         sort_keys=True)
        # 保留每一個原始 key：送成功後要讓它們各自標記為「已送出」，
        # 不然下次重新掃描各自的來源檔案時，誰都對不上這個合併後的新
        # 鍵，於是每次都被誤判成新資料、無止盡地重送（資料不會錯，
        # 只是白工）。key 仍取第一個當作這個項目的代表鍵。
        out.append({"key": m["keys"][0], "merged_keys": m["keys"],
                    "fingerprint": fp, "payload": m["payload"]})
    return out


class JournalGone(Exception):
    """伺服器回 410：這則 journal 已不存在，重送永遠不會成功（#27312）。

    跟一般例外分開，是因為 404 仍可能是權限問題（被移出專案、議題轉私有），
    那種要留在 pending 繼續重試；只有 410 才確定可以隔離。
    """


def post(base: str, key: str, journal_id: int, body: dict, timeout: float = 15.0) -> str:
    """回傳 'ok'、'exists'；410 拋 JournalGone，其他錯誤原樣拋出讓呼叫端留待重試。"""
    req = urllib.request.Request(
        f"{base}/issue_provenance/journals/{journal_id}.json",
        data=json.dumps(body).encode(),
        headers={"X-Redmine-API-Key": key, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return "ok"
    except urllib.error.HTTPError as exc:
        # 409 表示這一則已經有用量記錄了。那是正常結果，不是失敗：重跑
        # 採集器本來就該是安全的，把它當錯誤會讓每次執行都堆一批假警報。
        if exc.code == 409:
            return "exists"
        if exc.code == 410:
            raise JournalGone(exc.read().decode(errors="replace")) from exc
        raise


def record_rejected_write_rows(gone: list[tuple[int, dict, str]]) -> None:
    """把因 410 隔離的逐則寫入連同原因寫進獨立的紀錄檔（#27312）。

    做法與 record_rejected_daily_rows 相同：不悄悄消失，事後查得到；寫檔
    失敗不讓採集器本身報錯。
    """
    if not gone:
        return
    try:
        WRITE_REJECTED_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with WRITE_REJECTED_LOG_PATH.open("a") as fh:
            for journal_id, payload, reason in gone:
                fh.write(json.dumps({
                    "rejected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "journal_id": journal_id,
                    "reason": reason,
                    "payload": payload,
                }, ensure_ascii=False) + "\n")
    except OSError:
        pass


def retry_rejected(base: str, key: str, dry_run: bool = False,
                   path: Path | None = None) -> dict:
    """重放因 410 隔離的逐則寫入（#27561）。

    伺服器現在對「journal 已被刪除、但那一列的用量是空的」這種情況會接受補寫
    （回 201），其餘仍回 410。所以隔離檔裡的紀錄可以安全重送：補回的從檔案裡
    移除，伺服器說已有用量（409）的也移除，仍回 410 或暫時性失敗的留著。
    dry_run 只列出，不送出也不改檔。"""
    path = path or WRITE_REJECTED_LOG_PATH
    result = {"recovered": 0, "exists": 0, "still_gone": 0, "failed": 0, "total": 0}
    if not path.exists():
        return result
    entries = []
    for line in path.read_text().splitlines():
        if line.strip():
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue
    result["total"] = len(entries)
    kept = []
    for e in entries:
        jid = e.get("journal_id")
        tokens = (e.get("payload") or {}).get("tokens", {})
        if dry_run:
            print(f"  journal {jid}  token 合計 {sum(tokens.values()):,}  （dry-run，未送出）")
            kept.append(e)
            continue
        try:
            outcome = post(base, key, jid, e["payload"])
        except JournalGone:
            result["still_gone"] += 1
            kept.append(e)
            continue
        except Exception as exc:  # noqa: BLE001 — 暫時性失敗：留著，下次再試
            result["failed"] += 1
            kept.append(e)
            print(f"  journal {jid} 失敗：{exc}", file=sys.stderr)
            continue
        result["recovered" if outcome == "ok" else "exists"] += 1
    if not dry_run:
        tmp = path.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in kept))
        tmp.replace(path)
    return result


def retry_rejected_all(args) -> dict:
    """對機器層級與每個資料夾目的地各重放一次它自己的隔離檔（#29136）。

    每一筆一律送回當初那台主機：隔離檔本來就是各目的地各一份，不看現在在哪個資料夾執行。
    資料夾目的地：金鑰檔讀不到或對方主機沒有用量功能（404）就整份跳過、檔案原樣留著。"""
    dests, _ = build_destinations(load_project_map(), args.base)
    total = {"recovered": 0, "exists": 0, "still_gone": 0, "failed": 0, "total": 0}
    for dest in dests.values():
        if dest_blocker(dest, args.dry_run) is not None:
            continue
        with use_destination(dest):
            key = "" if args.dry_run else api_key()
            r = retry_rejected(dest["base"], key, args.dry_run)
        for k in total:
            total[k] += r[k]
    return total


def post_daily(base: str, key: str, rows: list[dict], timeout: float = 20.0) -> dict:
    """送一批每日台帳列。伺服器整批一個交易——任何一列不合法就整批拒絕。

    回傳 {"inserted":, "updated":} 是成功；{"ok": False, "error": ...} 是
    伺服器判定資料本身不合法（422，例如指到不存在的議題），這種不會因為
    重送而變好，呼叫端不應該無限重試同一批；其他錯誤（網路、5xx）往外拋，
    留給呼叫端決定要不要重試。
    """
    req = urllib.request.Request(
        f"{base}/issue_provenance/daily.json",
        data=json.dumps({"rows": rows}).encode(),
        headers={"X-Redmine-API-Key": key, "Content-Type": "application/json", **VERSION_HEADER},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        if exc.code == 422:
            body = exc.read().decode(errors="replace")
            try:
                msg = json.loads(body).get("error", body)
            except ValueError:
                msg = body
            return {"ok": False, "error": msg}
        raise


ROW_ERROR_RE = re.compile(r"^row (\d+):")


class DailyPostError(Exception):
    """post_daily_resilient 送出時遇到網路／伺服器暫時性錯誤（非 422）往外拋。

    附帶 remaining（還沒送出、該留到下次重試）與 rejected（已經在這次重試
    迴圈裡確定是哪一列資料本身有問題、記錄下原因、不會再回到 pending 裡）—
    呼叫端需要兩者才能正確更新狀態，不能只知道「失敗了」。
    """

    def __init__(self, remaining: list[dict], rejected: list[tuple[dict, str]], message: str) -> None:
        super().__init__(message)
        self.remaining = remaining
        self.rejected = rejected


def post_daily_resilient(
    base: str, key: str, items: list[dict], timeout: float = 20.0
) -> tuple[list[dict], list[tuple[dict, str]], dict | None, str | None]:
    """送每日台帳整批，一列一列地把「資料本身不合法」的列隔離掉。

    伺服器整批一個交易，任何一列不合法就整批 422——這是伺服器該有的行為
    （半套資料比沒有資料更難查）。但呼叫端如果因此把整批當成失敗丟掉，
    後果是同一批裡其他合法的用量也跟著消失：來源檔案在送出結果出爐前
    就已經被標成「已掃描」（見 _scan_and_send），這些列不會再被重新產生，
    一去不回（#27090 驗收第十組實測踩到：2026-09-19 當天 6 次批次因為單一
    列指向不存在的議題而整批遺失）。

    422 的錯誤訊息固定是「row N: 原因」（N 是這次送出的陣列位置，見
    DailyUsage.prepare／guard_against_duplicates!），這個位置在整批裡是
    確定的、不是猜的，所以可以把第 N 列單獨挑出來隔離，其餘的重新送一次。
    隔離不等於補救——議題真的不存在就是救不回來，但至少被記下來、
    不是悄悄消失，而且不會拖累同一批裡其他本來合法的列。

    如果錯誤訊息認不出格式（例如「rows is empty」這種整批性、不是針對
    某一列的錯誤），沒辦法只挑一列隔離而不誤殺其他列，此時整批原樣
    回傳給呼叫端當結構性錯誤處理，不在這裡瞎猜。

    回傳 (sent_items, rejected, result, structural_error)：
    - sent_items：最後一次成功送出的那些 item（呼叫端拿去標記 daily_sent）。
    - rejected：[(item, 原因), ...]，被隔離掉、不會再重試的列。
    - result：成功時是伺服器回應的 {"inserted":, "updated":}；全部被隔離掉
      而完全沒有東西可送時是 None。
    - structural_error：認不出是哪一列時的錯誤訊息；其餘情況為 None。
    """
    remaining = list(items)
    rejected: list[tuple[dict, str]] = []
    while remaining:
        try:
            result = post_daily(base, key, [it["payload"] for it in remaining], timeout=timeout)
        except Exception as exc:  # noqa: BLE001 — 網路/5xx，留給呼叫端決定要不要重試
            raise DailyPostError(remaining, rejected, str(exc)) from exc

        if result.get("ok") is not False:
            return remaining, rejected, result, None

        match = ROW_ERROR_RE.match(str(result.get("error", "")))
        idx = int(match.group(1)) if match else -1
        if match is None or not 0 <= idx < len(remaining):
            return [], rejected, None, result.get("error")

        rejected.append((remaining.pop(idx), result["error"]))

    return [], rejected, None, None


def record_rejected_daily_rows(rejected: list[tuple[dict, str]]) -> None:
    """把被隔離的每日台帳列連同原因寫進一份獨立的紀錄檔。

    排程觸發時沒有人盯著終端機，只印在標準輸出的東西會隨下次執行的
    輸出被沖掉。這份檔案讓「哪一列被隔離、為什麼」在事後還查得到——
    不遺失指的是「不悄悄消失」，不是「一定要送得進去」（議題真的不存在
    就是送不進去）。寫入失敗（例如磁碟滿了）不應該讓採集器本身也跟著
    報錯，所以吞掉例外，跟 log_run 的做法一致。
    """
    if not rejected:
        return
    try:
        DAILY_REJECTED_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with DAILY_REJECTED_LOG_PATH.open("a") as fh:
            for item, reason in rejected:
                fh.write(json.dumps({
                    "rejected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "key": item.get("key"),
                    "reason": reason,
                    "payload": item.get("payload"),
                }, ensure_ascii=False) + "\n")
    except OSError:
        pass


def update_auth_flag(code: int | None, path: Path | None = None) -> None:
    """依 fetch_resets 的授權結果更新旗標檔：被拒就寫、通過就刪、沒問成就不動。

    寫檔失敗不讓採集器本身報錯（跟 log_run 同一套慣例）。"""
    path = path or AUTH_FLAG_PATH
    try:
        if code in (401, 403):
            path.parent.mkdir(parents=True, exist_ok=True)
            first = None
            try:
                first = json.loads(path.read_text()).get("since")
            except (OSError, ValueError):
                pass
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            path.write_text(json.dumps({"code": code, "since": first or now, "ts": now}))
        elif code == 0:
            path.unlink(missing_ok=True)
    except OSError:
        pass


def log_run(record: dict) -> None:
    """每次執行都留一行紀錄，不管是誰觸發、成功還是失敗。

    #27090 排程改走事件觸發（session 開始、議題轉 Resolved、手動執行），
    不是固定時間的 cron；「失敗時看得出來」因此不能靠人盯著終端機，只能
    先把結構化的執行紀錄留下來——之後要怎麼把失敗變顯眼（跳出警告、發
    通知），等累積夠了再決定，這裡只負責不遺漏。寫入失敗（例如磁碟滿了）
    本身不應該讓採集器的結果跟著報錯，所以吞掉例外。
    """
    try:
        RUN_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with RUN_LOG_PATH.open("a") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ----------------------------------------------------------------------
# 當前區間（寫 note 時一併帶上）
# ----------------------------------------------------------------------

def emit_pending(session: str | None, base: str = DEFAULT_BASE) -> int:
    """印出「上次歸帳到現在」的用量，格式就是 plugin 標頭吃的那一份。

    這是排程的替代方案：與其事後掃描補記，不如在寫 note 的當下把數字
    一起帶上 —— journal 編號在那個當下才是確定的，而數字由這支腳本算，
    不是由模型申報它看不到的東西。
    """
    if session:
        candidates = list(PROJECTS_DIR.glob(f"*/{session}.jsonl"))
        if not candidates:
            print(json.dumps({"error": f"找不到工作階段 {session}"}, ensure_ascii=False))
            return 1
        path = candidates[0]
    else:
        files = sorted(PROJECTS_DIR.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime)
        if not files:
            print(json.dumps({"error": "找不到任何對話紀錄"}, ensure_ascii=False))
            return 1
        # 最近異動的那一個就是正在進行的這一段。
        path = files[-1]

    # 這段期間若有直接打 REST API 的寫入（#28065），那段用量歸給那次寫入，不能再被
    # 下一次 MCP 寫入帶走一次。hook 必須快而且寧可不帶也不能壞：任何失敗都退回舊行為
    # （不比對），絕不讓查詢拖垮寫入。
    # 比對要對著這個 session 真正寫入的那台主機、用那把金鑰（#29136）；跨目的地的就不比對。
    api_matches: dict = {}
    try:
        files = sorted(PROJECTS_DIR.glob("*/*.jsonl"))
        dests, folder_dest = build_destinations(load_project_map(), base)
        parts = partition_files(files, folder_dest)
        did = next((d for d, ps in parts.items() if ps is None or str(path) in ps), DEFAULT_DEST_ID)
        if did != MIXED_DEST:
            ps = parts.get(did)
            same = files if ps is None else [p for p in files if str(p) in ps]
            with use_destination(dests[did]):
                api_matches, _stats, _unresolved = resolve_api_matches(
                    [path], same, dests[did]["base"], api_key(),
                    since=time.time() - PENDING_LOOKBACK_SECONDS, timeout=PENDING_LOOKUP_TIMEOUT)
    except (Exception, SystemExit):  # noqa: BLE001
        api_matches = {}
    _segments, leftover, session_id, _day_chunks = parse_transcript(path, api_matches)
    if leftover is None or session_id is None:
        # 上一次寫入之後還沒有新的用量。回一個明確的空，而不是一份全是
        # 零的payload —— 送出零會在 Redmine 留下「這則 note 沒花任何成本」
        # 的紀錄，那是一句和事實不同的話。
        print(json.dumps({"pending": False}, ensure_ascii=False))
        return 0

    print(json.dumps({"pending": True, **payload_for(leftover, session_id)}, ensure_ascii=False))
    return 0


# ----------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="AI 用量採集器（Redmine #27061／#27090）")
    ap.add_argument("--dry-run", action="store_true", help="只報告，不送出")
    ap.add_argument("--verbose", action="store_true", help="逐筆列出")
    ap.add_argument("--base", default=os.environ.get("REDMINE_BASE_URL", DEFAULT_BASE))
    ap.add_argument("--pending", action="store_true",
                    help="輸出當前工作階段「上次歸帳到現在」的用量（JSON），供寫 note 時一併帶上")
    ap.add_argument("--session", help="指定工作階段；省略時取最近異動的那一個")
    ap.add_argument("--correct-batch", action="store_true",
                    help="回溯校正指定 session 裡連續建立的那一批子票的用量分攤（#27163）")
    ap.add_argument("--baseline", action="store_true",
                    help="把目前所有可歸屬的區間標記為已處理但不送出，作為「從此刻開始」的起點")
    ap.add_argument("--rescan-all", action="store_true",
                    help="忽略「檔案沒變就跳過」的快取，強制對全部本機逐字稿重新解析一次"
                         "（撿漏＋修正舊演算法算錯的部分；posted／daily_sent 的防重送機制"
                         "照舊生效，不影響任何已經正確送達的紀錄）。ALGO_VERSION 提升時，"
                         "任何一次正常執行都會自動觸發一次，不必手動加這個旗標，見 #27248")
    ap.add_argument("--retry-rejected", action="store_true",
                    help="重放因 410 隔離的逐則寫入（#27561）：伺服器端該列用量為空的會被補回，"
                         "其餘留在隔離檔。搭配 --dry-run 只列出不送出")
    ap.add_argument("--trigger", default="manual",
                    help="這次執行是誰觸發的（manual／session_start／issue_resolved／…），"
                         "只用來寫進執行紀錄，不影響行為")
    args = ap.parse_args()

    if args.pending:
        return emit_pending(args.session, args.base)

    if args.retry_rejected:
        r = retry_rejected_all(args)
        print(f"隔離檔共 {r['total']} 筆：補回 {r['recovered']}、伺服器已有 {r['exists']}、"
              f"仍已不存在 {r['still_gone']}、暫時失敗 {r['failed']}")
        return 0 if r["failed"] == 0 else 1

    if args.correct_batch:
        # 手動、一次性的動作，不是排程掃描——不搶鎖也不寫執行紀錄，跟
        # --pending 一樣的道理：它不碰 STATE_PATH，跟自動掃描不會互相踩到。
        return run_batch_correction(args)["exit_code"]

    started = time.time()
    lock = acquire_lock()
    if not lock:
        # 三個觸發點（session 開始、議題轉 Resolved、手動執行）彼此不知道
        # 對方存不存在，同時各跑一次是常態而不是例外。兩邊都對著同一批
        # 對話紀錄重算，算出來的值理論上一樣，蓋掉彼此不會錯；但落地順序
        # 顛倒時，先算好、後落地的那次可能把後算好、先落地的那次覆蓋成
        # 比較舊的數字——當下不算錯，但暫時性地少算了一段。與其冒這個
        # 風險，同一時間只准一個真的跑，其餘的直接讓下一次觸發去補。
        log_run({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "trigger": args.trigger, "dry_run": args.dry_run,
            "ok": True, "skipped_lock_held": True,
            "duration_s": round(time.time() - started, 2),
        })
        print("另一個採集器正在執行中，這次跳過（避免同時上傳互相覆蓋）")
        return 0

    try:
        try:
            result = _run_destinations(args)
        except Exception as exc:  # noqa: BLE001
            # 排程改走事件觸發，沒有人盯著終端機——例外往外拋一樣要被記下來，
            # 不能只在拋出的當下印一次就消失（#27090 驗收第九組）。
            log_run({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "trigger": args.trigger, "dry_run": args.dry_run,
                "ok": False, "crashed": True, "error": str(exc),
                "duration_s": round(time.time() - started, 2),
            })
            raise
    finally:
        release_lock(lock)

    result["ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    result["trigger"] = args.trigger
    result["dry_run"] = args.dry_run
    result["duration_s"] = round(time.time() - started, 2)
    result["ok"] = result["exit_code"] == 0
    if RESETS_AUTH in (401, 403) and not (args.dry_run or args.baseline):
        # 沒有東西要送時 exit_code 仍是 0，但金鑰被拒的那次不該記成 ok:true
        result["auth_failed"] = RESETS_AUTH
        result["ok"] = False
    if result.get("dest_failed"):
        # 資料夾層級的目的地失敗（金鑰檔讀不到、被拒）：明確標成失敗，不退回機器層級（#29136）
        result["ok"] = False
    log_run(result)
    return result["exit_code"]


def _run_destinations(args) -> dict:
    """依對話的 cwd 把每份對話紀錄分給它的目的地，各自跑一輪（#29136）。

    傳回的是機器層級那一輪的結果（形狀與改版前一致），另外附上 destinations（各資料夾目的地的
    摘要）、mixed_files（跨目的地而不送的份數）、dest_failed。非預設目的地先跑、預設最後跑：
    RESETS_AUTH 這個全域旗標要停在機器層級那一輪的值，main 才判得對。"""
    pmap = load_project_map()
    dests, folder_dest = build_destinations(pmap, args.base)
    parts = partition_files(sorted(PROJECTS_DIR.glob("*/*.jsonl")), folder_dest)
    mixed = sorted(parts.pop(MIXED_DEST, None) or [])
    summaries: list[dict] = []
    dest_failed = False
    other_exit = 0
    for did in [d for d in dests if d != DEFAULT_DEST_ID]:
        dest = dests[did]
        allowed = parts.get(did) or set()
        entry = {"id": did, "base": dest["base"], "folders": len(dest["folders"]), "files": len(allowed)}
        summaries.append(entry)
        with use_destination(dest):
            has_state = STATE_PATH.exists()
        if not allowed and not has_state:
            entry["status"] = "no_files"
            continue
        block = dest_blocker(dest, args.dry_run)
        if block:
            entry["status"], entry["detail"] = block
            if block[0] in ("key_missing", "auth_failed"):
                dest_failed = True
            print(f"[目的地 {did} {dest['base']}] {block[1]}")
            continue
        sub = copy.copy(args)
        sub.base = dest["base"]
        print(f"[目的地 {did} {dest['base']}] 資料夾 {len(dest['folders'])} 個、對話 {len(allowed)} 份")
        with use_destination(dest):
            r = _scan_and_send(sub, allowed)
        entry["status"] = "done"
        entry["exit_code"] = r["exit_code"]
        entry["write_ledger"] = r["write_ledger"]
        entry["daily_ledger"] = r["daily_ledger"]
        entry["reconcile"] = r["reconcile"]
        if RESETS_AUTH in (401, 403):
            entry["status"], entry["auth_failed"] = "auth_failed", RESETS_AUTH
            dest_failed = True
        other_exit = max(other_exit, r["exit_code"])
    if mixed:
        print(f"有 {len(mixed)} 份對話紀錄的 cwd 指向不同目的地（對話中途換過資料夾），"
              "為免送錯主機，這幾份不送")
    result = _scan_and_send(args, parts.get(DEFAULT_DEST_ID))
    result["exit_code"] = max(result["exit_code"], other_exit)
    if summaries:
        result["destinations"] = summaries
    if mixed:
        result["mixed_files"] = len(mixed)
    if dest_failed:
        result["dest_failed"] = True
    return result


def _scan_and_send(args, allowed: set[str] | None = None) -> dict:
    state = load_state()
    posted = set(state.get("posted", []))
    gone_ids = set(state.get("gone", []))
    daily_sent: dict[str, str] = state.get("daily_sent", {})
    correction_tracked: dict[str, str] = state["correction_files"]
    key = "" if args.dry_run else api_key()

    # 演算法版本升級時，自動視同這次帶了 --rescan-all（#27248）：不用等
    # 有人手動記得跑，下一次任何正常排程或手動執行就會自己補上一次全量重掃。
    auto_rescan = state.get("rescanned_at_algo_version") != ALGO_VERSION
    force_rescan = args.rescan_all or auto_rescan
    if auto_rescan and not args.dry_run:
        print(f"演算法版本升級到 {ALGO_VERSION}（上次全量重掃是 "
              f"{state.get('rescanned_at_algo_version')}），本次自動做一次全量重新掃描")

    # Server 端 Reset（Redmine #27260）：查有沒有任何範圍在自己上次檢查之後
    # 被清空過。dry-run 不查——那時 key 是空字串，查了也只是白問，dry-run
    # 本來就只是報告目前看得到什麼，不該有任何跟伺服器互動的副作用。
    # --baseline 也不查：那個模式的既有保證是「不呼叫任何 API，只標記本地
    # 狀態」（#27163），純粹是重新設定本機的起點，跟伺服器端發生過什麼
    # Reset 是兩件不相干的事——baseline 之後的下一次正常執行，該有的
    # 資料仍然一筆都不會少，只是慢一輪才問到。
    resets = [] if (args.dry_run or args.baseline) else fetch_resets(
        args.base, key, state.get("last_reset_check"))
    if not (args.dry_run or args.baseline) and ACTIVE_DEST_IS_DEFAULT:
        update_auth_flag(RESETS_AUTH)   # 旗標檔說的是機器層級金鑰，資料夾目的地不碰它
    reset_days: set[str] = set()
    for r in resets:
        reset_days |= days_in_range(r["range_from"], r["range_to"])
    # None（從未查過）也要更新——第一次執行時 posted／daily_sent 都還是空的，
    # 反應歷史 Reset 沒有東西可以重送，等於無操作，但仍要記下「查到這裡了」，
    # 下次才不會重複整段歷史。resets 為空時沿用舊值：伺服器沒有新東西，
    # 沒有理由往前推進查詢起點（沒有意義，但也沒有正確性上的必要）。
    latest_reset_at = max((r["reset_at"] for r in resets), default=None)
    if resets and not args.dry_run:
        print(f"偵測到 {len(resets)} 筆 Server 端 Reset，涵蓋 {len(reset_days)} 天——"
              "這些天會忽略本地既有的去重紀錄，強制重新掃描重送")

    files = sorted(PROJECTS_DIR.glob("*/*.jsonl"))
    if allowed is not None:   # #29136：只處理分給這個目的地的對話紀錄
        files = [p for p in files if str(p) in allowed]
    scanned = skipped = 0
    to_send: list[tuple[int, dict]] = []
    issue_to_send: list[tuple[int, dict]] = []   # REST 建票沒有 journal：掛在議題建立列（#28065）
    posted_issues = set(state.get("posted_issues", []))
    vanished: list[tuple[str, str, str]] = []    # (台帳去重鍵, 檔案路徑, session)：先前送過、這次不再產生的列
    # 每一筆：{"key":, "fingerprint":, "payload":}。key 以檔案路徑＋日期／歸屬／
    # 議題組成，用來判斷這筆資料自上次送出後有沒有變過，不必每次都重送。
    daily_items: list[dict] = []
    # 每一筆：(session_id, compute_batch_correction 算出來的 {issue_id: usage} 字典)。
    batch_todo: list[tuple[str, dict[int, dict], str]] = []

    # 直接打 REST API 的寫入（#28065）：先替所有「這次要重新解析」的檔案，把 Bash 呼叫
    # 對上伺服器記的 API 寫入。dry-run 也查（只是 GET，沒有副作用）；--baseline 不查，
    # 它的承諾是不呼叫任何 API。
    parse_paths = [p for p in files
                   if force_rescan or reset_days
                   or state["files"].get(str(p)) != f"{p.stat().st_mtime_ns}:{p.stat().st_size}"]
    api_matches: dict[str, list[dict]] = {}
    api_stats: dict | None = None
    api_unresolved: set[str] = set()
    if not args.baseline and parse_paths:
        lookup_key = key
        if not lookup_key:
            try:
                lookup_key = api_key()
            except SystemExit:
                lookup_key = ""
        if lookup_key:
            api_matches, api_stats, api_unresolved = resolve_api_matches(
                parse_paths, files, args.base, lookup_key)
            if not api_stats["ok"]:
                print("查詢伺服器的 API 寫入紀錄失敗：本次不比對直接 REST 寫入，"
                      f"含 Bash 呼叫的 {len(api_unresolved)} 個檔案下次執行會重新解析")

    for path in files:
        stat = path.stat()
        fingerprint = f"{stat.st_mtime_ns}:{stat.st_size}"
        file_genuinely_stale = state["files"].get(str(path)) != fingerprint
        # reset_days 非空時也比照 force_rescan：不知道哪個檔案含有落在被
        # Reset 範圍內的資料之前，唯一能不漏掉的做法是全部重新解析一次——
        # 跟演算法版本升級的全量重掃是同一個道理，只是觸發原因不同，所以
        # 不跟 force_rescan／auto_rescan 混在同一個變數裡，下面的送出判斷
        # 需要分清楚「這次為什麼要重新看這個檔案」（Redmine #27260）。
        main_stale = force_rescan or bool(reset_days) or file_genuinely_stale
        # 自動觸發的全量重掃（演算法升級，非使用者手動帶 --rescan-all）對完全沒
        # 動過的檔案，只補「有實際碰過議題」的部分——note_issue 的換題判定前提
        # 是至少讀寫過一張議題，attribution=none 的段落結構上不可能被那個 bug
        # 影響到，出現差異只會是這台機器同時有其他 session 在跑、檔案內容或
        # 計算時機本身的雜訊，不是這次修法要處理的範圍（#27248 實測踩到：
        # 55 億 token 的「none」台帳差異，追下去發現是量測當下的雜訊，不是這次
        # 演算法差異）。手動帶 --rescan-all 的人是自己要看完整結果，不受此限制。
        suppress_none_daily = auto_rescan and not args.rescan_all and not file_genuinely_stale
        # 批次校正（#27163）用自己的一份 fingerprint：這支功能是後來才加的，
        # 不能因為主掃描早就標記過某個檔案沒動過，就永遠不去補做這個檔案的
        # 批次校正——兩者獨立判斷，各自決定要不要重新處理這個檔案。演算法升級
        # 只影響 parse_transcript（主掃描），跟批次校正是不相干的另一套邏輯，
        # 不強制重跑後者。
        correction_stale = correction_tracked.get(str(path)) != fingerprint
        if not main_stale and not correction_stale:
            skipped += 1
            continue

        # 檔案沒動過就整個跳過，動過的整份重掃，而不是從上次的位移接續:
        # 累積差要從區間開頭算起，從中途接手會把一段拆成兩半各記一次。
        # 重複解析的成本遠小於算錯的代價，而且 posted／daily_sent 會擋下重送。
        if main_stale:
            segments, _leftover, session_id, day_chunks = parse_transcript(path, api_matches)
            scanned += 1
            if session_id is not None:
                for seg in segments:
                    if seg.get("api") and seg.get("journal_id") is None:
                        # REST 建票：沒有 journal，用量掛議題建立列（#28065）。
                        if seg["issue_id"] in posted_issues and seg.get("date") not in reset_days:
                            continue
                        issue_to_send.append((seg["issue_id"], payload_for(seg, session_id)))
                        continue
                    # posted 正常擋掉已經送過的 journal——但如果這一則剛好落在
                    # 被 Reset 的範圍內，伺服器那一列的用量欄位已經被清空，
                    # 「本地記得送過」跟「伺服器上還在」不再是同一件事，這時
                    # 要無視 posted、當作沒送過一樣重送（見 IssueProvenance#create：
                    # 用量欄位是 NULL 時不會回 409，重送本來就會被接受）。
                    if seg["journal_id"] in posted and seg.get("date") not in reset_days:
                        continue
                    if seg["journal_id"] in gone_ids:
                        continue  # 已確認 journal 不存在（#27312），Reset 範圍也不例外
                    to_send.append((seg["journal_id"], payload_for(seg, session_id)))

                # 這份檔案有 API 寫入歸屬的話，none 段落也一定要重算——上面那條「結構上不可能
                # 受影響」的前提在這裡不成立：被拿走用量的正是這些段落（#28065）。
                suppress_none = suppress_none_daily and not any(seg.get("api") for seg in segments)
                current_keys: set[str] = set()
                for chunk in merge_daily_chunks(day_chunks):
                    row_key = f"{path}::{chunk['date']}::{chunk['attribution']}::{chunk['issue_id']}"
                    current_keys.add(row_key)
                    if suppress_none and chunk["attribution"] == "none":
                        continue  # 見上：自動全量重掃不動這段，維持原有指紋，留給正常增量掃描處理
                    row_fp = json.dumps(
                        [chunk["tokens"], chunk["requests"], chunk["prompts"], chunk["errors"]],
                        sort_keys=True)
                    # 同樣的道理：指紋相同代表「本地算出來的數字沒變」，但
                    # Reset 清掉的是伺服器那一列，不是本地這份指紋所代表的
                    # 計算結果——指紋比對在這裡不能拿來當作「不必重送」的
                    # 理由，被 Reset 的日期一律重送一次。
                    if chunk["date"] not in reset_days and daily_sent.get(row_key) == row_fp:
                        continue  # 自上次成功送出後沒有變化，不必重送
                    daily_items.append({"key": row_key, "fingerprint": row_fp,
                                         "payload": payload_for_daily(chunk, session_id)})
                # 先前送過、這次重新解析後不再產生的台帳列（用量改掛 journal 之後，那一天那
                # 張議題可能整列消失）。只送「這次算出來的列」不會撤回伺服器上已經存在的列，
                # 同一段用量就會同時在兩張表——#27562 的重複計入就是這個形狀（#28065）。
                prefix = f"{path}::"
                for k in daily_sent:
                    if k.startswith(prefix) and k not in current_keys and k.split("::")[-3] not in reset_days:
                        vanished.append((k, str(path), session_id))
                if str(path) not in api_unresolved:
                    state["files"][str(path)] = fingerprint

        if correction_stale:
            events, csession_id = parse_creation_events(path)
            correction_tracked[str(path)] = fingerprint
            if events and csession_id:
                batch_todo.append((csession_id, compute_batch_correction(events), str(path)))

    daily_dims: dict[str, list] = state["daily_dims"]
    if vanished:
        def dim_of(k: str) -> tuple:
            if k in daily_dims:
                d, sess, iid = daily_dims[k]
                return (d, sess, iid)
            fpath, date, _attr, iid = k.rsplit("::", 3)
            return (date, Path(fpath).stem, None if iid == "None" else int(iid))

        gone_keys = {k for k, _, _ in vanished}
        covered = {(it["payload"]["usage_date"], it["payload"]["ai_session"], it["payload"]["issue_id"])
                   for it in daily_items}
        live_paths = {str(p) for p in files}
        covered |= {dim_of(k) for k in daily_sent if k not in gone_keys and k.split("::")[0] in live_paths}
        for k, _fpath, sess in vanished:
            date, attr, iid = k.rsplit("::", 3)[1:]
            iid = None if iid == "None" else int(iid)
            dim = (date, sess, iid)
            if dim in covered:
                # 同一個伺服器維度還有別的來源（同一個 session 跨檔案）：不歸零，免得把別人那份
                # 也蓋掉；這把鍵本身不再需要追蹤。
                daily_sent.pop(k, None)
                daily_dims.pop(k, None)
                continue
            daily_items.append({"key": k, "fingerprint": ZERO_FP, "payload": {
                "usage_date": date, "ai_session": sess, "issue_id": iid, "attribution": attr,
                "ai_name": AI_NAME, "ai_model": "unknown", "ai_effort": None,
                "ai_prompts": 0, "ai_requests": 0, "ai_errors": 0,
                "tokens": {t: 0 for t in TOKEN_KEYS}}})

    # 上次沒送成功的先試，失敗的原因通常是暫時的
    retry = state.get("pending", [])
    queue = [(e["journal_id"], e["payload"]) for e in retry
             if e["journal_id"] not in posted and e["journal_id"] not in gone_ids] + to_send
    daily_items = collapse_daily_items(state.get("daily_pending", []) + daily_items)

    if args.baseline:
        # 「從現在開始」的落實方式：把既有的一律記為已處理，之後只會送新的。
        # 不是刪掉它們，而是標記 —— 刪掉的話，下一次掃描又會把同一批算成
        # 新的，於是永遠補不完也永遠停不下來。
        marked = {jid for jid, _ in queue}
        posted |= marked
        state["posted"] = sorted(posted)
        state["pending"] = []
        for item in daily_items:
            for k in item.get("merged_keys", [item["key"]]):
                daily_sent[k] = item["fingerprint"]
        state["daily_sent"] = daily_sent
        state["daily_pending"] = []
        save_state(state)
        print(f"已將 {len(marked)} 筆既有區間（含每日台帳 {len(daily_items)} 筆）標記為已處理，未送出任何資料")
        print("往後只會送出新產生的用量")
        return {"exit_code": 0, "baseline": True,
                "journal_baselined": len(marked), "daily_baselined": len(daily_items),
                "resets": {"count": len(resets), "days": len(reset_days)}}

    issue_retry = [(e["issue_id"], e["payload"]) for e in state.get("pending_issues", [])
                   if e["issue_id"] not in posted_issues]
    issue_queue = issue_retry + issue_to_send
    sent = exists = failed = 0
    write_delivered_tokens = 0  # 驗收第八組：報表要能對得上帳，只算真的送達的
    still_pending: list[dict] = []
    gone_rows: list[tuple[int, dict, str]] = []
    for journal_id, body in queue:
        if args.dry_run:
            if args.verbose:
                total = sum(body["tokens"].values())
                print(f"  [dry-run] journal {journal_id}: {total:,} token, {body['requests']} 請求")
            continue
        try:
            result = post(args.base, key, journal_id, body)
            posted.add(journal_id)
            # exists（409）代表這筆用量本來就已經在伺服器上，不是這次沒送到——
            # 一樣算「送達」，不是「無法處理」。
            write_delivered_tokens += sum(body["tokens"].values())
            if result == "exists":
                exists += 1
            else:
                sent += 1
            if args.verbose:
                print(f"  journal {journal_id}: {result}")
        except JournalGone as exc:
            # 不算 failed、不放回 pending：重送永遠不會成功，留著只會讓每次
            # 執行都以 exit_code 1 收場，把真正需要處理的失敗淹沒掉（#27312）。
            gone_ids.add(journal_id)
            gone_rows.append((journal_id, body, str(exc)))
            if args.verbose:
                print(f"  journal {journal_id}: 已不存在，隔離")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            still_pending.append({"journal_id": journal_id, "payload": body})
            if args.verbose:
                print(f"  journal {journal_id}: 失敗 {exc}")

    still_pending_issues: list[dict] = []
    for iid, body in issue_queue:
        if args.dry_run:
            if args.verbose:
                print(f"  [dry-run] 議題建立列 #{iid}: {sum(body['tokens'].values()):,} token")
            continue
        try:
            result = post_issue_usage(args.base, key, iid, body)
            posted_issues.add(iid)
            write_delivered_tokens += sum(body["tokens"].values())
            if result == "exists":
                exists += 1
            else:
                sent += 1
        except Exception as exc:  # noqa: BLE001
            failed += 1
            still_pending_issues.append({"issue_id": iid, "payload": body})
            if args.verbose:
                print(f"  議題建立列 #{iid}: 失敗 {exc}")

    daily_report = None
    daily_delivered_tokens = 0  # 驗收第八組：只算真的送達的，隔離／待重試的不算
    if args.dry_run:
        if args.verbose:
            for item in daily_items:
                total = sum(item["payload"]["tokens"].values())
                print(f"  [dry-run] 台帳 {item['key']}: {total:,} token，"
                      f"歸屬 {item['payload']['attribution']}，議題 {item['payload']['issue_id']}")
    elif daily_items:
        try:
            sent_items, rejected, result, structural_error = post_daily_resilient(
                args.base, key, daily_items)
        except DailyPostError as exc:
            # 網路或伺服器暫時的問題：還沒送出的（exc.remaining）留到下次重試；
            # 這次迴圈裡已經確定是哪一列資料本身有問題的（exc.rejected）已經
            # 各自記下原因，不放回 pending，否則下次又會把它跟好資料湊成同一批。
            state["daily_pending"] = exc.remaining
            record_rejected_daily_rows(exc.rejected)
            daily_report = f"送出失敗，將於下次執行重試：{exc}"
            if exc.rejected:
                daily_report += f"；另有 {len(exc.rejected)} 筆資料本身不合法已隔離，見 {DAILY_REJECTED_LOG_PATH}"
        else:
            record_rejected_daily_rows(rejected)
            if structural_error is not None:
                # 錯誤訊息認不出是哪一列（整批性的結構錯誤），沒辦法只挑一列
                # 隔離而不誤殺其他列。重送不會變好，不放進 daily_pending 無限
                # 重試——失敗要看得見，但不是看不見的死迴圈。來源資料改變時
                # （檔案內容變了）下次會重新產生並再試。
                state["daily_pending"] = []
                daily_report = f"送出失敗，不會自動重試同一批：{structural_error}"
            else:
                for item in sent_items:
                    p = item["payload"]
                    zero = is_zero_payload(p)
                    for k in item.get("merged_keys", [item["key"]]):
                        if zero:
                            # 全 0 覆蓋列送出了：這把鍵的任務結束，不再追蹤，免得每次重掃
                            # 同一個消失的維度又送一次。
                            daily_sent.pop(k, None)
                            daily_dims.pop(k, None)
                        else:
                            daily_sent[k] = item["fingerprint"]
                            daily_dims[k] = [p["usage_date"], p["ai_session"], p["issue_id"]]
                daily_delivered_tokens = sum(
                    sum(it["payload"]["tokens"].values()) for it in sent_items)
                state["daily_sent"] = daily_sent
                state["daily_pending"] = []
                inserted = result.get("inserted", 0) if result else 0
                updated = result.get("updated", 0) if result else 0
                daily_report = f"新增 {inserted}，更新 {updated}"
            if rejected:
                daily_report += f"；隔離 {len(rejected)} 筆資料本身不合法（見 {DAILY_REJECTED_LOG_PATH}）"

    # 批次校正（#27163）：跟寫入紀錄表／每日台帳不同軌——DELETE＋POST 本身
    # 就是覆蓋式的，沒有「已存在就跳過」的必要，也沒有 pending 重試佇列；
    # 單筆失敗只影響那一張議題，不影響同一批裡的其他張。
    batch_correction = {"sessions": 0, "corrected": 0, "skipped": 0, "failed": 0, "gone": 0}
    for csession_id, final, cpath in batch_todo:
        if not final:
            continue
        batch_correction["sessions"] += 1
        r = apply_batch_corrections(final, csession_id, args.base, key, args.dry_run, args.verbose)
        for k in ("corrected", "skipped", "failed", "gone"):
            batch_correction[k] += r[k]
        if r["failed"] and not args.dry_run:
            # create_issue 的用量只剩這一條路徑（#27562）：校正有任何一張送失敗，
            # 就別把這個檔案標成「校正過了」，下次執行才會再試一次，不會永遠漏記。
            correction_tracked.pop(cpath, None)

    state["posted"] = sorted(posted)
    state["pending"] = still_pending
    state["posted_issues"] = sorted(posted_issues)
    state["pending_issues"] = still_pending_issues if not args.dry_run else state.get("pending_issues", [])
    state["gone"] = sorted(gone_ids)
    record_rejected_write_rows(gone_rows)
    if not args.dry_run:
        # 這次是完整跑過一輪（不是 dry-run），且沒有中途拋例外才會走到這裡，
        # 代表目前這個演算法版本已經對全部本機檔案生效過一次——往後除非又
        # 升版，不用再自動重掃。
        state["rescanned_at_algo_version"] = ALGO_VERSION
        # 這一輪已經對 reset_days 涵蓋的日期強制重新掃描並重送過，下次不用
        # 再重複問到同一批 Reset。resets 為空（沒有新 Reset）時不動這個值，
        # 沿用上次查到的起點即可。
        if latest_reset_at:
            state["last_reset_check"] = latest_reset_at
        save_state(state)

    attributed = sum(sum(b["tokens"].values()) for _, b in queue + issue_queue)
    daily_total = sum(sum(item["payload"]["tokens"].values()) for item in daily_items)
    print(f"檔案：掃描 {scanned}，未變動略過 {skipped}")
    total = attributed + daily_total
    if total:
        print(f"用量：寫入紀錄表 {attributed:,} token（{100 * attributed / total:.1f}%），"
              f"每日台帳 {daily_total:,}（{100 * daily_total / total:.1f}%）")
    delivered = write_delivered_tokens + daily_delivered_tokens
    unprocessable = total - delivered
    if args.dry_run:
        print(f"待送出：寫入紀錄表 {len(queue)} 筆、每日台帳 {len(daily_items)} 筆"
              "（dry-run，未送出也未寫入狀態）")
    else:
        print(f"寫入紀錄表：送出 {sent}，已存在 {exists}，失敗待重試 {failed}"
              + (f"；隔離 {len(gone_rows)} 筆 journal 已不存在（見 {WRITE_REJECTED_LOG_PATH}）"
                 if gone_rows else ""))
        if daily_report:
            print(f"每日台帳：{daily_report}")
        # 驗收第八組：四個數字要能對得上帳——送達的兩邊相加，加上仍然無法
        # 處理的（失敗待重試、已隔離、或整批留待下次），要等於這次處理的總量。
        # 「無法處理」是這次執行結束當下的狀態，不是「永遠救不回來」：待重試
        # 的下次還會再試，只有已隔離的才是真的救不回來（見 daily_usage_rejected.jsonl）。
        print(f"對帳：總量 {total:,}（寫入紀錄表 {write_delivered_tokens:,} ＋ "
              f"每日台帳 {daily_delivered_tokens:,} ＋ 仍無法處理 {unprocessable:,}）")
    if api_stats and api_stats["ok"] and api_stats["intervals"]:
        print(f"直接 REST 寫入：伺服器列 {api_stats['rows']}，歸屬 {api_stats['matched']}，"
              f"歧義跳過 {api_stats['ambiguous']}，別人已記帳跳過 {api_stats['foreign_measured']}，"
              f"無 Bash 區間涵蓋 {api_stats['unclaimed']}"
              + (f"；台帳消失列覆蓋為 0：{sum(1 for it in daily_items if is_zero_payload(it['payload']))}"
                 if vanished else ""))
    if batch_correction["sessions"]:
        print(f"批次校正：{batch_correction['sessions']} 個 session，"
              f"校正 {batch_correction['corrected']}，已存在 {batch_correction['skipped']}，"
              f"議題已不存在或不可見而略過 {batch_correction['gone']}，"
              f"失敗 {batch_correction['failed']}"
              + ("（dry-run，未送出）" if args.dry_run else ""))
    return {
        "exit_code": 1 if (failed or batch_correction["failed"]) else 0,
        "scanned": scanned, "skipped": skipped,
        "write_ledger": {"sent": sent, "exists": exists, "failed": failed, "gone": len(gone_rows),
                          "tokens": attributed, "delivered_tokens": write_delivered_tokens},
        "daily_ledger": {"rows": len(daily_items), "tokens": daily_total, "result": daily_report,
                          "delivered_tokens": daily_delivered_tokens},
        "batch_correction": batch_correction,
        "api_writes": api_stats,
        "reconcile": {"total": total, "delivered": delivered, "unprocessable": unprocessable},
        "rescan_all": force_rescan, "auto_rescan": auto_rescan, "algo_version": ALGO_VERSION,
        "resets": {"count": len(resets), "days": len(reset_days)},
    }


if __name__ == "__main__":
    sys.exit(main())
