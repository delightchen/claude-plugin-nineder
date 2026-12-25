---
name: nineder-skill
description: 當使用者輸入 `/nineder-skill`，或說「這台機器怎麼裝公司的 Skill」「幫我設定 Redmine／Google 連線」「公司有哪些 Skill 我還沒裝」「我的 Skill 是不是舊了」「我的 plugin／collect.py 是不是最新版」「新機器要怎麼開始」時使用。本 skill 是公司 Skill 的單一來源同步器與新機器的唯一安裝入口：跑「機器健檢七格」（Redmine API key 鑰匙檔、兩個 MCP 的註冊與登入、Skill 同步、Google 帳號綁定），缺哪格補哪格；耐德集團工作區已核可（Published）的 Skill 由它自動裝進 ~/.claude/skills/ 並保持一致，其他專案的列出並給一列一支的安裝指令。只讀不寫 Redmine。要產出新 Skill 或升版是 /redmine-skill-create；要換綁 Google 帳號可直接用 /nineder-google-login。執行期間對使用者說的話一律繁體中文。
---

> 版本：v1.16（2026-12-25）｜方法正本：Redmine #26915

**v1.16 新增**（#29410）：過渡期結束，只有 `Published` 視為已核可；`Resolved` 不再安裝、更新，也不能 `--install`，已裝的版本維持不動。

**v1.15 新增**（#29410）：Skill 的核可狀態改版過渡期，`Resolved` 與 `Published` 都視為已核可——47 自動安裝與更新、其他專案的安裝指令、`--install`、跨專案下架的同名防護一律兩者都認。清單改為抓全部狀態後依狀態名稱篩選（`Published` 是結案狀態）。`Cancelled`／`Rejected` 下架與審查中不下架的行為不變。下一版 v1.16 移除 `Resolved`。

**v1.14 新增**（#27363）：`sync.sh` 覆蓋或下架任何 skill 前後，自動在 `~/.claude/skills` 這個 git repo 留底——覆蓋前先把舊版 commit、同步結束後把本輪安裝／更新／停用的結果用一顆 commit 記下（訊息列出 skill 名稱與舊版號 → 新版號，標明同步器產生）。只 add／commit 同步器動到的路徑，不用 `git add .`，開發中（`.nineder-dev`）與個人 skill 不會被帶進去；沒有變動不產生空 commit；不是 git repo 或 git 失敗時同步照常完成、只印一行提示。起因：同步器整個目錄 rmtree 再搬新版，而該 repo 自 2026-09-17 起沒人 commit，「歷史版本靠本機 git」的政策兜底實際上不成立。

**v1.13 新增**：第 1 格修好金鑰（驗證 HTTP 200）後，立刻跑一次採集器補送累積的用量，不必等下次開對話或議題轉 Resolved；並以執行紀錄判斷補送結果。起因：金鑰失效期間採集器每天失敗、用量累積在本機，修好後若不立刻送，使用者看不到修復有沒有成功。

**v1.12 新增**：金鑰失效不再靜默。`sync.sh --auto` 遇到 Redmine 回 401／403 時印一行警告（原本直接 return，
什麼都不說）；第 1 格補上「檔案存在但 `key.valid` 為 false」最常見的原因與一條不把金鑰打在指令列的修復法
（`pbpaste`），並要求修好後驗證 HTTP 200。起因：2026-11-10 起有使用者的鑰匙檔失效，AI 用量採集器（collect.py）
每天被 401 擋掉，本機日誌 `ok:false`，但 SessionStart 沒有任何提示、伺服器端也看不出來。

**v1.11 新增（"#27320":https://redmine.nineder.com/issues/27320 ）**：`sync.sh --auto`／`--sync`
會把 `~/.claude/nineder/bin/` 裡比 plugin 來源舊或缺少的開機腳本自動補齊，並印一行「已更新
N 支開機腳本」。起因是 plugin 4.1.11 之前的 `bin/bootstrap.py` 找不到桌面版的組織派發目錄，
只用桌面版的機器 `bin/` 永遠不會自己更新；而每次 SessionStart 舊版 bootstrap 仍會呼叫本檔
`--auto`，所以由這裡補一次，之後交回 bootstrap 自己維持。來源的找法同步改成與 plugin 4.1.11
相同：掃 `CLAUDE_PLUGIN_ROOT`、組織派發目錄（`~/Library/Application Support/Claude/local-agent-mode-sessions/*/*/rpm/*`）、
CLI marketplace 與 CLI cache，只認 name 為 redmine 且有 scripts/ 的目錄，取版本最高的一份——
不會被很久沒更新的 CLI cache 帶回舊版。這一步只動本機檔案，**放在鑰匙檢查之前**，沒有 Redmine
API key 的機器也會補；`bin/` 不存在代表這台機器沒裝過 plugin 的 hook，不自己建立；`--dry-run`
只回報不複製。同時更正 v1.10 對 GitHub 的描述：GitHub 上的是 GitLab main 的**私有鏡像**，不是
翻譯過的公開版。

**v1.10 新增（"#27248":https://redmine.nineder.com/issues/27248）**：報告加第五塊「Plugin
開機腳本版本」——列出 `ai_usage_inline.py`／`collect.py` 這些 redmine plugin 的 Python 腳本
是不是最新版，比對基準是本機找得到的 redmine plugin 目錄（來源都是 `nineder/claude/plugin`
的 main；v1.11 起含組織派發目錄）。這是全新的一塊，跟原本「一～四」講的 Skill(SKILL.md) 同步完全是兩件事：這裡查的
是 Python 腳本，不是 Skill。比對基準只在本機找得到 GitLab 來源時才查得到（CLI marketplace
或剛好在 plugin 呼叫情境下）；純組織派發、在終端機獨立跑的機器查不到，`sync.sh` 會誠實回
`source_found: false`，這一塊改成建議使用者打 `/redmine:setup`，不強行給錯的答案。

**v1.9 修正（重要，推翻 v1.5～v1.8 對「四」的定義）**：「四、自己安裝技能」從 v1.5 建立
以來一直被錯誤定義成「幫你把第三塊缺的裝起來的指令區」——正確語意其實是「這台機器上，
除了公司機制（47 自動裝、其他專案給指令裝）以外，自己另外裝上去、公司管不到的 skill 有
哪些」，內容是 `local_other`。安裝指令改回歸屬第三塊本身（表格＋尚未安裝清單＋緊接著的
安裝指令，三者同一塊），第四塊改成單純列出 `local_other`。v1.5～v1.8 期間「三、四怎麼分」
反覆改了四次，都是在錯的前提（四＝安裝指令區）下微調順序，這一版才是真正的修正。

**v1.6 新增**：報告裡的 `local_other` 一句話帶過，改為預設列出完整名稱清單——分成
「第三塊已出現過（有 Skill 票、只是不在 47）」與「沒有對應 Skill 票（個人或專案自建）」
兩類分別列名，不再只寫一句「非 47 集合，不動」卻不帶名字。詳見下方「報告格式」。

# 公司 Skill 同步與機器健檢 (`/nineder-skill`)

**無論使用者用什麼語言輸入，執行本 skill 期間對使用者說的每一句話都必須是繁體中文。**

本 skill 有兩個身份：**背景同步器**（plugin 的 SessionStart hook 每次開對話呼叫
`scripts/sync.sh --auto`，靜默，有變動才印一行）與**互動健檢**（使用者輸入 `/nineder-skill`
時由你執行下面的七格）。兩者共用同一支 `scripts/sync.sh`。規格正本在
"#26915":https://redmine.nineder.com/issues/26915 ，分發模型在
"#26309":https://redmine.nineder.com/issues/26309 附加資訊【分發模型 v2】。

回覆中任何 Redmine 議題編號一律輸出成指向 `https://redmine.nineder.com/issues/編號` 的超連結
（#26311 第 16 條）。人的操作手冊正本是耐德集團工作區 Wiki 頁「Claude Code 新機器安裝」
（ https://redmine.nineder.com/projects/47/wiki/Claude_Code_新機器安裝 ），
健檢報告的頁首要附這個連結。

## 三條硬規則

1. **只讀不寫 Redmine。** 不建票、不留言、不改票面、不碰附檔。
2. **鑰匙由使用者自己貼。** 不要請使用者把 API key 貼進對話，也不要自己讀出鑰匙檔的內容；
   給他一段指令，他在自己的終端機執行。你只驗「檔在不在、能不能通」。
3. **砍光同名只在一個地方、只在驗證通過之後。** `sync.sh` 已經把這件事做死：先下載、驗證
   （首行 frontmatter、檔內版本＝票頭版本）、才刪 `~/.claude/skills/名稱/` 再解開。你不要
   另外寫 `rm -rf`；非 47 集合的目錄、plugin cache、專案層 `.claude/skills/` 一律不動，
   同名影子只警告。

## 機器健檢七格（互動模式主流程，順序固定，缺哪格補哪格）

先跑一次盤點，拿到 JSON 再決定哪幾格要動：

```bash
bash ~/.claude/skills/nineder-skill/scripts/sync.sh --report
```

JSON 欄位：`key`（`source` 是 env／file／null、`valid`）、`mcp`（兩個 server 有沒有註冊在
`~/.claude.json`）、`auto`（47 每支：`name`、`local`、`remote`、`state` 為 ok／install／update／
ahead／dev／failed）、`others`（非 47 的已核可票：`state` 為 ok／missing／outdated，與
`install_cmd`）、`shadows`、`disabled`、`dev_skipped`、`failed`、`local_other`（本機非 47 集合
的目錄）、`last_sync`、`wiki`。
**v1.4 新增**：`registry`（`ok`／`error`／`entries`，抓 `deprecated-registry.json` 的狀態）、
`registry_disabled`（跨專案下架的清單）、`registry_conflict`（該下架的名字現在有已核可的
票在用，本次跳過）、`registry_malformed`（registry 裡的壞資料，已擋下不處理）。
**v1.5 新增**：`auto`／`others` 每列多一個 `subject`（該 Skill 票的 Redmine 議題標題原文），
供渲染報告時抽「說明」欄用，不是給 Claude 拿去整段照抄。

| 格 | 檢查什麼 | 通過的長相 | 缺了怎麼修 |
| --- | --- | --- | --- |
| 1 | Redmine API key 鑰匙檔 | `key.valid` 為 true | 見下方「第 1 格」 |
| 2 | Redmine MCP 已註冊 | `mcp["nineder-redmine"]` 為 true，且工具清單有 `nineder-redmine` | `command -v claude` 有東西才執行：`claude mcp add --scope user --transport http nineder-redmine https://mcp.nineder.com/redmine/mcp` |
| 3 | Google MCP 已註冊 | `mcp["nineder-google"]` 為 true，且工具清單有 `nineder-google` | 同上：`claude mcp add --scope user --transport http nineder-google https://mcp.nineder.com/google/mcp` |
| 4 | Redmine MCP 已登入 | `get_current_user` 成功 | 請使用者執行 `claude mcp login nineder-redmine`；同意頁**貼剛才那一把 key** |
| 5 | Google MCP 已登入 | `google_whoami` 呼叫成功（不論 linked） | 請使用者執行 `claude mcp login nineder-google`；同意頁**貼同一把 key** |
| 6 | Skill 同步 | `auto` 裡沒有 install／update／failed | `bash ~/.claude/skills/nineder-skill/scripts/sync.sh --auto`，把印出的行轉述給使用者 |
| 7 | Google 帳號已綁定 | `google_whoami` 回 `linked` 為 true | 用 Skill tool 呼叫 `nineder-google-login` 接手；可跳過 |

**為什麼是這個順序**：第 4、5 格同意頁貼的就是第 1 格那把 key，所以第 1 格最先；第 7 格的
`/nineder-google-login` 是第 6 格從 Redmine 裝上來的，所以第 6 格在前。同一把 key 三處用——
不要讓使用者去「我的帳戶」拿三次。

### 第 1 格——鑰匙檔

`key.source` 為 null 或 `key.valid` 為 false 時，告訴使用者：到 Redmine 右上角「我的帳戶」→
右側「API 存取金鑰」→「顯示」，複製那一串，然後**在自己的終端機**把下面指令的中文字換成金鑰
執行（桌面版 bash 區塊有 Run 按鈕，但要先把中文字換掉再按）：

```bash
mkdir -p ~/.claude/nineder && chmod 700 ~/.claude/nineder && printf '%s\n' '把這一段換成你的 API 存取金鑰' > ~/.claude/nineder/redmine_api_key && chmod 600 ~/.claude/nineder/redmine_api_key && echo 鑰匙檔已建立
```

做完再跑一次 `--report` 看 `key.valid`。`valid` 為 false 而檔案存在＝**金鑰被重設過、舊檔已失效**
（最常見，使用者在「我的帳戶」按過「重設」，或管理員重設過）、貼錯、或該帳號被鎖，不要自己猜，請他重貼。

**更不暴露金鑰的修法（優先用這個）**：請使用者在「我的帳戶」按「顯示」並**複製**金鑰，說「已複製」後，
由你執行（金鑰不會出現在指令列、對話或 shell 歷史）：

```bash
mkdir -p ~/.claude/nineder && chmod 700 ~/.claude/nineder && pbpaste | tr -d '[:space:]' > ~/.claude/nineder/redmine_api_key && chmod 600 ~/.claude/nineder/redmine_api_key && echo 鑰匙檔已更新
```

接著驗證，**只看狀態碼，不印金鑰**，必須是 `HTTP 200` 才算修好：

```bash
curl -s -o /dev/null -w "HTTP %{http_code}\n" -H "X-Redmine-API-Key: $(cat ~/.claude/nineder/redmine_api_key)" https://redmine.nineder.com/issue_provenance/resets.json
```

非 200 就請使用者重新複製一次，不要自己換端點試。

**驗證 200 之後，立刻補送**（v1.13）：直接呼叫採集器本體，跟自動觸發是同一支檔案；累積多時可能跑幾十秒，耐心等它結束：

```bash
python3 ~/.claude/nineder/bin/collect.py --trigger nineder_skill
```

接著只看最後一行執行紀錄，不要自己猜：

```bash
tail -1 ~/.claude/nineder/collector_runs.jsonl
```

`"ok": true` 就是補送完成，告訴使用者「累積的用量已送出」；`"ok": false` 且含 `401`＝金鑰仍被拒，回到上一步請他重新複製；`"ok": false` 但沒有 401＝其他失敗（例如逐則寫入有幾筆 failed），照實說「已送出一部分，剩下的下次執行會重試」，不要說全部完成。找不到 `~/.claude/nineder/bin/collect.py`＝這台沒裝 plugin 的開機腳本，略過這一步並告知使用者。若使用者是因為
「AI 用量沒進 Redmine」而來，可先看 `tail -3 ~/.claude/nineder/collector_runs.jsonl`：出現
`401: Unauthorized` 就是這一格的問題。**環境變數 `REDMINE_API_KEY` 也算**（CLI 使用者的舊習慣），但桌面版
的 hook 讀不到 shell 變數，所以新機器一律引導建鑰匙檔。

### 第 2、3 格——註冊 MCP

先 `command -v claude`。找不到＝這台沒裝 CLI（IDE 擴充或桌面版的 PATH 不一定有），不要假裝
成功，請使用者裝 CLI 或到終端機執行。找得到就用 Bash 直接執行 `claude mcp add`（這只是
寫設定，不用先問）。**一定要 `--scope user`**，不然只註冊在目前這個資料夾。

### 第 4、5 格——登入

`claude mcp login` 會開瀏覽器到 mcp.nineder.com 的同意頁，要貼 Redmine API key——就是第 1 格
那一把。請使用者自己執行（開瀏覽器、貼 key 都不是你該代做的事）；環境開不了瀏覽器就加
`--no-browser` 讓它印網址。登入完成後工具清單若還沒出現對應工具，請使用者**新開對話再輸入
`/nineder-skill`**，本 skill 會從缺的那一格接著做——不要在同一個 session 硬試。

### 第 6 格——同步

跑 `sync.sh --auto`（不是 `--report`），它只印有變動的行：已安裝／已更新／已停用／未安裝原因／
同名影子／其他專案可裝幾支／**（v1.4）跨專案下架（見 registry）／名字現在有已核可的票在用
故跳過下架**。逐字轉述，再補一句「新開對話才會載入剛裝的 skill」。`--auto` 若什麼都沒印＝已是
最新。

### 第 7 格——Google 帳號綁定

第 6 格之後 `nineder-google-login` 應該已在 `~/.claude/skills/`。`google_whoami` 回
`linked` 為 false 時，用 Skill tool 呼叫 `nineder-google-login`，由它負責 `google_login`、把
授權頁開在右欄內建瀏覽器、等使用者完成、再 `google_whoami` 確認。它還沒被載入（同 session
剛裝）就請使用者新開對話後輸入 `/nineder-google-login`。使用者說不用 Google → 這格標
「未綁定（已跳過）」，之後報告照樣顯示，不催。

## 報告格式（互動模式最後一定要給）

頁首一行（v1.3 新增本 skill 自己的版號＋版號日期，讓使用者一眼核對是不是最新）：
`nineder-skill vX.Y（版號日期）`（讀本檔開頭那行 `> 版本：`）＋ Wiki 手冊連結 ＋
`last_sync.at`（沒有就寫「尚未同步過」）。然後五塊，順序固定：

### 「說明」欄怎麼抽（第二、三塊共用）

每列的 `subject` 是該 Skill 票的 Redmine 議題標題，格式固定為
`<類別> Skill：/<名稱> —— <一句話用途>【正本，勿結案】`（類別、結尾方框標記可能因票而略
有差異，但一定用全形雙連字號「——」把前綴與正文分開）。抽法：取 `——` 之後、結尾中文
方括號 `【...】`（若有）之前的那一段文字，去掉前後空白，就是「說明」欄。抓不到 `——`
就整段 `subject` 當說明，不要留空。**只放這一句話，不要整段照抄 `subject`，也不要另外
去讀 frontmatter 的 `description`**——那段是給 Claude 判斷觸發條件用的，寫進表格格子只會
把表格撐爆。

**一、健檢七格**：一張表，每格一列，狀態用 ✅／❌／⏭（已跳過），❌ 的那格後面接一句
「怎麼修」。

**二、耐德集團工作區（自動）**：`auto` 每支一列——議題連結、名稱、說明、本機版本、
Redmine 版本、狀態（最新／已更新／本機領先／開發中／失敗原因）。`disabled` 有東西時列出
搬到哪裡。

**三、其他專案（人工）**：只要 `others` 不是空陣列，不論每支的 `state` 是 ok／missing／
outdated，一律用跟第二塊**同一套表格格式**完整列出：議題連結、名稱、說明、本機版本、
Redmine 版本、狀態（已裝最新／未安裝／本機落後有新版可更新）。`others` 是空陣列時，這一
塊改成一句話「目前沒有其他專案的 Skill 可看」，不畫空表格。

表格下面**同一塊**接著做兩件事，都算在第三塊裡、不要拆開：先列「尚未安裝／可更新：」
子清單，只列 `state` 不是 ok 的名稱與狀態（例：「select99-quote-import（未安裝）」）；
**緊接著每支一個 bash 區塊放 `install_cmd`**（桌面版一鍵 Run），區塊正上方一行寫「名稱
（議題連結）」方便對照：

```bash
~/.claude/skills/nineder-skill/scripts/sync.sh --install 26xxx
```

全部都是 ok 時，這個子清單與安裝指令一併省略，只留上面的表格。

**四、自己安裝技能**：跟第三塊完全無關，是另一件事——這一塊回答的是「這台機器上，除了
公司機制（47 自動裝、其他專案給指令裝）以外，還有哪些 skill 是自己裝上去、公司管不到
的」。內容就是 `local_other`（本機非 47 集合的目錄），逐一列出名稱，**不要只講一句「非
47 集合，不動」卻不帶名字**，分兩類：跟第三塊 `others` 的 `name` 對得上的（有對應 Skill
票、只是不在 47，代表是從其他專案手動裝的），不重複整段說明，只講一句「見上表」；其餘
沒有對應 Skill 票的（個人或專案自建目錄），逐一列出名稱。`local_other` 是空陣列時，第
四塊改成一句話「這台機器上沒有 47 集合以外的 skill」。其中 `redmine-skill` 是本 skill
改名前的舊版，可提醒使用者自行移除（`rm -rf ~/.claude/skills/redmine-skill`），不代刪。

**五、Plugin 開機腳本版本**（v1.10，v1.11 改來源找法，`plugin`）：跟前面四塊完全無關，查的是
redmine plugin 的 Python 腳本（`ai_usage_inline.py`／`collect.py` 這些），不是 SKILL.md。
v1.11 起背景同步（`--auto`）已經會自動補齊舊的腳本，這一塊是給人看的確認。`source_found`
是 `false` 時（v1.11 起代表本機連組織派發目錄都找不到任何 redmine plugin），改成一句話：
「這台機器找不到 redmine plugin，沒辦法判斷開機腳本是不是最新版；建議打 `/redmine:setup`」，
不畫表格、不猜。
`source_found` 是 `true` 時：先講一句「比對基準：`nineder/claude/plugin` v`{version}`」，
接著 `files` 每支列一列（檔名＋狀態：已是最新／舊版需要更新／未安裝／讀取失敗）；全部都是
`ok` 時這一塊只留一句「本機所有開機腳本都已經是最新版」，不畫表格。只要有任何一支不是
`ok`，表格下面接一個 bash 區塊給手動更新指令（桌面版一鍵 Run）：

```bash
python3 {root}/scripts/bootstrap.py
```

（`{root}` 換成 `plugin.root` 的實際路徑）這會重新掃描並只複製有差異的檔案到
`~/.claude/nineder/bin/`，跟下次自動開新對話時會做的事完全一樣，差別只是現在就能跑、
不用等。

其餘一句話帶過：`shadows` 每筆列完整路徑，說明同名並存會讓 Claude 載到哪一份不確定；
plugin cache 的影子在 plugin 4.0.0 之後會自然消失。

## 給維護者看的幾件事

- **開發保護**：正在本機改某支 47 的 skill 時，在該目錄放一個空檔 `.nineder-dev`，`sync.sh`
  就完全不碰它（報告標「開發中」）。改完、上傳、票頭推到新版後把標記拿掉，下次同步會裝回
  Redmine 版。沒有這個標記，本機領先的版本會被標「本機領先」但**不會被降級覆寫**。
- **下架去哪了**：47 的票改為 Cancelled 或 Rejected 時，本機目錄搬到 `~/.claude/nineder/disabled/名稱.disabled-日期`，
  不刪。不留在 `~/.claude/skills/` 底下改名，是因為留在那裡 Claude Code 會把它當成另一支 skill 載入。
- **自我更新**：本 skill 自己也是 47 的一張票（#26915）。升版後下次開對話 `sync.sh` 會連自己
  一起換掉；整支邏輯包在 `main()` 裡，bash 先讀完再執行，刪掉自己所在目錄不影響那一次執行。
- **不自我下架**（v1.1 修正其訊息措辭：它是「已安裝、刻意保留」，不是「未安裝」）：#26915 若不是已核可狀態（例如還在等核可、或被退回 In Progress），本機已裝的
  `nineder-skill` **保留不搬**，只在報告列一行。把同步器自己搬走會讓這台機器失去同步能力，
  要等 plugin 的 bootstrap 重種 seed 版才回得來——那可能比現裝的還舊。
- **要開放第二個自動安裝專案**：改 `sync.sh` 頂端 `AUTO_PROJECT_IDS`，並同步改 #26915 與 #26309。
- **cron 入口**：`sync.sh --sync` 與 `--auto` 相同，預設不排，使用者要自己 opt-in。
- **跨專案下架（v1.4，"#27129":https://redmine.nineder.com/issues/27129）**：`sync.sh` 額外讀取
  GitLab `nineder/claude/skills` 根目錄的 `deprecated-registry.json`（由 "#27128":https://redmine.nineder.com/issues/27128
  的 plugin 在任一 Skill 票轉 Cancelled／Rejected 時維護），name 欄位比對本機
  `~/.claude/skills/*/` 資料夾名稱，涵蓋全部 8 個 Skill tracker 專案，不限 47、不看安裝來源。
  比對到就搬進 `~/.claude/nineder/disabled/`，跟既有的 47 下架走同一套邏輯與安全閥
  （`.nineder-dev`、自我保護）。
  * **需要 token**：讀取這個檔案需要獨立的唯讀 GitLab token（Reporter＋`read_api`），存在
    `~/.claude/nineder/gitlab_read_token`（環境變數 `GITLAB_TOKEN` 也算，但桌面版 hook 讀不到
    shell 變數，一律引導建鑰匙檔）。沒有這把 token、或抓取失敗（網路不通、GitLab
    401/403/404、格式不是合法 JSON）→ **整段跳過下架偵測，不影響安裝／更新等其他功能**，
    比照缺 Redmine key 的 fail-open 處理，不需要另外加進機器健檢七格。
  * **不快取**：每次同步都抓最新，不在本機保留過期副本。
  * **名字重複使用防護**：如果 registry 裡標記停用的名字，現在剛好有另一張已核可的 Skill
    票在用（同名重新啟用），本次**不下架**，只記進 `registry_conflict` 並印一行提示——這個
    判斷不該由每台機器各自認定，registry 是全公司共用的同一份資料，真的要不要清掉舊項目
    留給人工或 #27128 處理。
  * **要不要建這把 token 是機器的自由選擇**：沒建也完全不影響現有功能，只是少了跨專案下架
    這一項；要啟用的話請系統整合部協助建立 Project Access Token。

## 退場條件

| 情況 | 改用什麼 |
| --- | --- |
| 要產出新 Skill 或替既有 Skill 升版 | `/redmine-skill-create`（ "#26921":https://redmine.nineder.com/issues/26921 ） |
| 只要換綁 Google 帳號 | `/nineder-google-login`（ "#26935":https://redmine.nineder.com/issues/26935 ） |
| 要查、建、改 Redmine 議題 | `/redmine` |
| 要管理 plugin 本身（安裝、更新、移除） | Claude Code 的 plugin 機制；plugin 現在只剩 bootstrap |
| 該 skill 只對一個人、一台機器成立 | 放個人目錄，不進 47；本 skill 不會動它 |
