# PAYUNi Hub — 統一金流團隊帳單平台

FastAPI + SQLAlchemy + Jinja2。串接 [統一金流 PAYUNi 整合式支付頁 UPP 2.0](https://docs.payuni.com.tw/web/#/7/34)。

## 功能
- **只有 Discord OAuth 登入**；第一位登入者成為總管理員
- **所有設定都在 WebUI**（存資料庫）：PAYUNi MerID / Hash Key / Hash IV / 測試區、Discord OAuth、對外網址
- 環境變數只有 `HOST`、`PORT`、`DATABASE_URL`、`FORWARDED_ALLOW_IPS`
- 團隊 → 成員（擁有者 / 成員）。**以 Discord ID 加入成員**，對方首次登入後自動補齊名稱與頭像
- 成員建立帳單（商品名稱 + 價格）→ 產生免登入付款連結，付款人可付款與查看狀態
- 統一金流的商品名稱為 `{團隊名稱}-{商品名稱}`
- 每個團隊自訂啟用的付款方式與手續費（`+N 元` 或 `+N %`，無條件進位）；**信用卡類（含 Apple/Google/Samsung Pay、銀聯、分期）一律不加收**
- 團隊預設 Discord Webhook，帳單可個別覆寫；建立 / 取號 / 付款成功時通知
- 團隊可看所有帳單紀錄、篩選、搜尋、取消，並可主動向統一金流查詢交易狀態
- **USDT 收款（OKX）**：收款地址、入帳紀錄都從 OKX API 讀取，台幣金額依 OKX 匯率自動換算，入帳後自動配對帳單

## 啟動
```bash
pip3 install -r requirements.txt
python3 app.py
# 設定：cp .env.example .env 後修改（系統環境變數優先於 .env）
```
`DATABASE_URL` 也可用 PostgreSQL（`postgresql+psycopg://...`，需另裝 driver）。

## 首次設定
1. 啟動後 console 會印出 **Setup Token**
2. 開啟 `/setup`，填入 Setup Token、對外網址、Discord Client ID / Secret
3. 到 Discord Developer Portal → OAuth2 加入 Redirect URI：`{對外網址}/auth/callback`
4. 用**同一個瀏覽器**以 Discord 登入 → 成為總管理員
5. 到「總管理」填入 PAYUNi 商店代號、Hash Key、Hash IV

## 付款流程
1. 付款人開啟 `/pay/{token}`，選擇付款方式（顯示手續費與總額）
2. 系統建立一筆 `MerTradeNo`，只開啟該付款方式，以 Form Post 導向 UPP
3. 統一金流回傳：
   - `NotifyURL` = `{對外網址}/payuni/notify`（背景通知，**僅支援 80/443 port**）
   - `ReturnURL` = `{對外網址}/pay/{token}/return`
4. 驗證 `HashInfo`、解密 `EncryptInfo`，比對金額一致才標記為已付款
5. ATM / 超商代碼取號後，付款頁會顯示繳費帳號 / 代碼與期限

## USDT 收款（OKX）
1. OKX → API 建立 API Key：權限只勾「讀取」、綁定伺服器 IP（建議用專用子帳戶，收款資金與主帳戶分開）
2. OKX 資金帳戶 → 充值 USDT，先在要開放的網路產生收款地址（預設 TRC20 / ERC20 / Polygon；OKX 沒有 BSC 網路）。入金帳戶設為資金帳戶或交易帳戶都可以
3. 總管理 → **USDT 收款**：填入 API Key / Secret / Passphrase、勾選網路，儲存後會自動讀取地址
4. 團隊設定啟用「USDT 虛擬貨幣」，可設定手續費（+N 元或 +N%）作為匯差保護

運作方式：
- **匯率**：OKX 官方 v5 API 沒有台幣報價，使用 okx.com 網站的公開端點（閃兌參考價，失敗時改用快捷買賣的賣出價）。超出設定的合理範圍或取不到時改用手動匯率；手動匯率留空則暫停 USDT 付款
- **報價**：付款人選擇網路後鎖定匯率，預設 30 分鐘有效。數量 = 台幣總額 ÷ 匯率，無條件進位到 0.01，再加上 0.0001–0.0099 的唯一尾數
- **配對**：OKX 一般帳戶每條網路只有固定地址，所有帳單共用，所以用「網路 + 精確數量 + 時間」配對入帳。有待付款報價時每 20 秒查詢一次 `deposit-history`；付款人也可以按重新整理。區塊確認中顯示「處理中」，OKX 入帳成功（state=2）才算已付款
- **逾期**：報價逾期後 24 小時內到帳仍會自動配對，這段期間尾數不會重複使用
- **未配對入帳**：數量不符（例如付款人被扣了提領手續費）或超過寬限期的入帳會列在「USDT 收款」頁，由總管理員手動指定帳單或忽略
- 重複付款、取消後付款沿用原本的異常偵測與 Discord 警告；退款需自行在 OKX 處理

## 對外 API
完整文件在平台上：`{對外網址}/docs/api`（公開頁面，側邊欄「API 文件」）。
- 團隊擁有者到 **團隊 → API** 產生金鑰（`Authorization: Bearer phk_…`，只存 SHA-256，明文只顯示一次）
- `POST /api/v1/bills` 建立、`GET /api/v1/bills/{id}` 查詢（`?refresh=true` 先向金流查詢）、`GET /api/v1/bills` 列出、`POST /api/v1/bills/{id}/cancel` 取消
- `order_id` 團隊內唯一，重複建立回 409，可避免重試時重複開單
- 狀態通知：帳單取號 / 付款 / 取消 / 異常入帳時 POST JSON 到團隊通知網址（或帳單 `notify_url`），`X-Hub-Signature: sha256=HMAC_SHA256(whsec, "{timestamp}.{body}")`；非 2xx 在 10 秒、1、5、30 分後重試，只送公開 https 位址

## 測試
```bash
.venv/bin/pip install pytest && .venv/bin/python -m pytest tests
```
測試區信用卡：`4147631000000001`，到期日與末三碼任意。ATM / 超商可在 PAYUNi 測試區後台按「模擬繳費」。

## 部署注意
- 放在 HTTPS 反向代理後（NotifyURL 需 80/443）
- 反向代理不在本機時，把它的 IP 設到 `FORWARDED_ALLOW_IPS`（預設 `127.0.0.1`），否則稽核紀錄的 IP 會是代理的 IP；切勿設為 `*`，任何人都能偽造 IP
- 若對外網址為 https，登入 cookie 會自動加上 `Secure`
