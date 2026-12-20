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

## 測試
```bash
.venv/bin/pip install pytest && .venv/bin/python -m pytest tests
```
測試區信用卡：`4147631000000001`，到期日與末三碼任意。ATM / 超商可在 PAYUNi 測試區後台按「模擬繳費」。

## 部署注意
- 放在 HTTPS 反向代理後（NotifyURL 需 80/443）
- 反向代理不在本機時，把它的 IP 設到 `FORWARDED_ALLOW_IPS`（預設 `127.0.0.1`），否則稽核紀錄的 IP 會是代理的 IP；切勿設為 `*`，任何人都能偽造 IP
- 若對外網址為 https，登入 cookie 會自動加上 `Secure`
