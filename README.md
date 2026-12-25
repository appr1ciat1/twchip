# twchip：台股籌碼資料庫

三大法人買賣超、外資持股、個股日成交、券商分點。**沒有通過驗證的資料不發布。**

設計與完整的驗證矩陣見 [docs/DESIGN.md](docs/DESIGN.md)。

## 它和舊專案有什麼不同

| 舊專案的問題 | 這裡的做法 |
|---|---|
| 用「執行當下的台北日期」判斷目標日，排程延遲就跨日失敗，券商分點永久漏 38 天 | 待辦由資料狀態決定；每小時重試；富邦用單日查詢補回任何一天 |
| 休市日存了他日資料、端點忽略日期回傳舊快照 | G1 回應日期必須等於請求日期；G5 當日內容不可與前一交易日相同 |
| TPEX 外資比率解析成 0，一年沒人發現 | H1 比率必須等於 持股／發行股數 |
| 自營商欄位錯抓成 0 | F3 外資＋投信＋自營 必須等於官方合計 |
| 只存淨額 | 保留官方每一類的買進、賣出、買賣超與合計 |
| 缺值補 0 | 缺值就是 NULL |
| 抓到就存，事後才驗 | 原始回應永久保存 → 檢查 → 通過才寫入 curated，否則隔離並告警 |

## 資料流

```
官方／富邦 ──► raw/（gzip＋sha256，只增不改）
                │
                ▼
             解析（依欄位名，不猜位置）
                │
                ▼
     單表檢查 G1–G7、Q、F、H、T ──► 跨表檢查（F4、H3、T5、T6）
                │                         │
        全部通過 ▼                  有阻擋性失敗 ▼
           curated/                    quarantine/ ＋ 工作流程失敗（寄信）
```

## 一次性設定

1. 在 GitHub 建立 repo。原始資料在私有 Hugging Face，網站在 Cloudflare Pages 並由 Access 保護，repo 本身只放程式。
2. 網站保護：照「網站（私人）」一節設定 Cloudflare。
3. 在 Hugging Face 建立 **寫入權限** 的 access token。
4. Settings → Secrets and variables → Actions：
   - Secret `HF_TOKEN`：上一步的 token
   - Variable `TWCHIP_HF_REPO`：例如 `yourname/twchip-data`（不存在會自動建立為私有）
   - Secret `CLOUDFLARE_API_TOKEN`、`CLOUDFLARE_ACCOUNT_ID`：見「網站（私人）」
   - （選用）Variable `TWCHIP_SITE_BROKER` 設為 `0` 可在網站上隱藏券商分點
5. Actions → **probe** → Run workflow，確認每個資料源的欄位與檢查結果。
6. Actions → **backfill** 分段回補；每段結束後 **pages** 會自動部署網站。
7. 新增 Variable `TWCHIP_DAILY` = `on`，打開每日排程與每週稽核。在這之前排程只會顯示 skipped。

8. 部署觸發器：照「每日觸發」一節設定，再到 Actions → **trigger** → Run workflow。

之後 **daily** 由 Cloudflare Worker 平日每小時觸發，有新資料時呼叫 **pages** 更新網站；
**audit** 每週日抽樣重抓比對，**keepalive** 每月保持 repo 活動。

## 每日觸發

GitHub 自己的排程在高負載時會被丟棄（實測一天 9 次只觸發 1 次），所以由 Cloudflare Worker（`trigger/`）
準時觸發 daily，GitHub 排程只當備援。對資料來源的請求量與控制方式見 `docs/DESIGN.md` §13。

| 設定 | 種類 | 值 |
|---|---|---|
| `TWCHIP_DISPATCH_TOKEN` | Secret | GitHub fine-grained token：只選這個 repo，權限只給 Actions = Read and write |
| `CLOUDFLARE_API_TOKEN` | Secret | 同網站用的那一個，另外加上 Account → Workers Scripts → Edit |

部署：Actions → **trigger** → Run workflow（第一次建議勾選「部署後立刻觸發一次 daily」）。
Worker 的執行紀錄在 Cloudflare → Workers & Pages → `twchip-trigger` → Cron Events。
`TWCHIP_DAILY` 不是 `on` 時，Worker 觸發的 daily 會被略過。
富邦分點在交易日當天 21:00 前不請求（過去實測都在 21:00 後才更新）。要調整就新增 Variable
`TWCHIP_FUBON_NOT_BEFORE`，例如 `20:30`；設成 `off` 停用。

## 指令

```
twchip probe [--date D] [--codes 2330,6488]   每個來源抓一次，印出解析與檢查結果（不寫入）
twchip run [--lookback 10]                    處理近期尚未完成的交易日
twchip backfill START END [--datasets ...]    依日期順序回補
twchip status [--days 30]                     每日各單位狀態
twchip sla [--lookback N]                     逾時或需人工確認 → 非零結束（預設查全部歷史）
twchip audit [--n 10] [--days 90]             隨機重抓過去資料逐列比對
twchip legacy-import ARCHIVE / legacy-compare 舊資料匯入與比對
twchip hf-pull / hf-push --since EPOCH        Hugging Face 同步
twchip bsr CODE                               證交所日報表人工稽核（需輸入驗證碼）
```

## 網站（私人）

`pages` workflow 把已驗證的資料預先算成 JSON，部署到 Cloudflare Pages。網站前面由 Cloudflare Access 保護，
只有指定的 Google 帳號登入後才看得到（Gmail 密碼 + Google 兩步驟驗證）。設計與安全順序見 `docs/DESIGN.md` §12。

| 設定 | 種類 | 值 |
|---|---|---|
| `CLOUDFLARE_API_TOKEN` | Secret | 權限：Account → Cloudflare Pages → Edit，以及 Account → Workers Scripts → Edit（觸發器用） |
| `CLOUDFLARE_ACCOUNT_ID` | Secret | Cloudflare 帳號 ID |
| `TWCHIP_CF_PROJECT` | Variable（選用） | Pages 專案名稱，預設 `twchip` |
| `TWCHIP_SITE_HOST` | Variable | 專案的網址，例如 `twchip.pages.dev`（名稱被占用時 Cloudflare 會加後綴，以實際為準） |
| `TWCHIP_SITE_LIVE` | Variable | Access 設定好、確認未登入會被擋下之後才設成 `yes`。之前只會部署不含資料的佔位頁 |

Access 設定順序（細節與踩過的坑見 `docs/DESIGN.md` §12）：

1. Zero Trust → Get started（Free 方案）。記下團隊網域，例如 `xxx.cloudflareaccess.com`。
2. Google Cloud 建 OAuth 用戶端（Web application）。Redirect URI 是 `https://<團隊網域>/cdn-cgi/access/callback`；
   Audience 保持 Testing，Test users 只放自己。
3. Zero Trust → Integrations → Identity providers → Google，按 Test 確認。
4. Pages 專案 → Settings → General → **Restrict previews**，再到 Zero Trust 編輯它建立的應用程式：
   兩組 Public hostname，`<專案>.pages.dev`（Subdomain 空白）與 `*.<專案>.pages.dev`。
5. 同一個應用程式：登入方式只留 Google；規則改成 Emails → 自己的 Gmail。
6. 無痕視窗逐一確認正式網址與預覽網址都跳到登入頁，pages 的「確認保護生效」全部「受保護」，再設 `TWCHIP_SITE_LIVE=yes`。

網站內容：

- **法人排行**：1／5／10／20／60 日累計買賣超，可依外資、投信、自營、合計或外資持股變化排序，可排除 ETF
- **個股**：收盤價、三大法人買賣超、外資持股比率、主力進出前 15 名（近 20 日可切換）
- **券商分點**：以代號識別，列出曾用名稱（券商合併或改名）與每次上榜紀錄
- **資料健康**：每日各單位發布狀態、各檢查通過率、近期未通過明細、舊資料比對結果

本機預覽：

```bash
twchip site --out site && python -m http.server -d site 8000
```

## 資料佈局（Hugging Face dataset）

```
raw/{source}/{YYYY}/{YYYYMMDD}/{key}__{sha12}.{ext}.gz
curated/{dataset}/{market}/{YYYY}/{YYYY-MM-DD}.parquet
quarantine/{dataset}/{market}/{YYYY}/{YYYY-MM-DD}.parquet
quality/{YYYY}/{YYYY-MM-DD}.json
meta/calendar.parquet、meta/holidays.parquet
legacy/
```

用 DuckDB 直接查：

```sql
select date, code, foreign_net/1000 as 外資張數
from read_parquet('data/curated/inst_flows/*/*/*.parquet')
where code = '2330' order by date desc limit 10;
```

## 已知限制與待確認

- **端點欄位已用實站驗證。** 2026-11-01 probe 與 2025-09-11 至 2026-10-30 共 273 個交易日的回補都通過檢查。官方改版時 G2（欄位名稱）會擋下，先跑 probe 確認。
- **T5 只能警告。** 已確認官方成交股數含鉅額交易、第三方網站分母不含，T5 已扣除鉅額交易並校正為 15%。但偵測率 77.1% 未達 80%，依規則不能改成阻擋。門檻與依據見 `docs/DESIGN.md` §4.6。
- **證交所日報表不自動辨識驗證碼。** 驗證碼的目的就是阻擋自動化。`twchip bsr` 讓你人工輸入，用於每日抽樣稽核。表單欄位是推定的，第一次請在本機手動跑通。
- **券商分點只有前 15 名。** 沒上榜的日子沒有資料，統計時不能當 0。
- **第三方網站。** 請自行確認使用條款；限速設定在 `config.py`。
- 資料可能包含延遲、缺漏、來源端修正或格式差異。此 repo 僅供資料存取與展示；任何使用者都應自行核對資料授權、正確性及適用性；不構成任何投資建議。
