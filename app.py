"""啟動：python3 app.py

設定讀取順序：系統環境變數 > .env 檔 > 預設值
只需要 HOST / PORT / DATABASE_URL（反向代理不在本機時另設 FORWARDED_ALLOW_IPS），其餘設定都在 WebUI。
"""
import os
from pathlib import Path


def load_dotenv(path: Path) -> None:
    """讀取 .env（KEY=VALUE，支援 # 註解、export 前綴與引號）。已存在的環境變數不覆寫。"""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        os.environ.setdefault(key, value)


# 必須在匯入 payuni_hub 之前載入，因為資料庫連線在匯入時就會讀 DATABASE_URL
load_dotenv(Path(__file__).resolve().parent / ".env")

import uvicorn  # noqa: E402

from payuni_hub.main import app  # noqa: E402

if __name__ == "__main__":
    uvicorn.run(app, host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "8000")),
                proxy_headers=True,
                # 只信任反向代理送來的 X-Forwarded-*，否則任何人都能偽造稽核紀錄的 IP
                forwarded_allow_ips=os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1"))
