"""运行配置：从环境变量和 SCITY_ENV_FILES 指定的文件读取，代码里不放任何密钥。

SCITY_SPEND_CAP_YUAN：累计模型费用上限（元），到了就不再调用模型；不设就不限制。
SCITY_WEB_SECRET：网页登录状态的签名密钥，网页后台必填。
SCITY_DEMO_ENROLL：设为 0 时，新来的人不再自动进演示班级和领演示点数，只认后台开课的名单。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILES = "~/.config/scity/ark.env:~/.config/scity/feishu-dev.env"
DEFAULT_MODEL = "doubao-seed-2-1-turbo-260628"

# 演示用的换算，不代表真实定价；真实价格放私有目录的 pricing.json。
DEMO_PRICING = {"default": {"input_per_1k": 1.0, "output_per_1k": 3.0}}

# 模型成本价（元 / 千 token），用于累计费用上限；真实价格放私有目录的 model_costs.json。
# 没有配置时按偏高的数估算，宁可提前拦截。
DEFAULT_COSTS = {"default": {"input_per_1k": 0.01, "output_per_1k": 0.03}}


def _read_env_files(paths: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in paths.split(":"):
        path = Path(raw).expanduser()
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip("\"'")
    return values


@dataclass(frozen=True)
class Settings:
    ark_api_key: str
    ark_base_url: str
    feishu_app_id: str
    feishu_app_secret: str
    database_url: str
    session_database_url: str
    private_dir: Path
    default_model: str
    pricing: dict = field(default_factory=dict)
    model_costs: dict = field(default_factory=dict)
    spend_cap_yuan: float | None = None
    demo_enroll: bool = True
    web_secret: str = ""
    upload_dir: Path = Path("data/uploads")  # 学生上传的文件（作业截图、图纸）
    feishu_tenant: str = ""  # 这套环境接的是哪个飞书企业（如“光辉城市”“玩出花漾”），登录时记到人身上

    def prompt(self, name: str, default: str) -> str:
        path = self.private_dir / "prompts" / f"{name}.md"
        return path.read_text(encoding="utf-8").strip() if path.is_file() else default


def load_settings() -> Settings:
    env = {**_read_env_files(os.environ.get("SCITY_ENV_FILES", DEFAULT_ENV_FILES)), **os.environ}
    data_dir = Path(env.get("SCITY_DATA_DIR", BACKEND_DIR / "data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    private_dir = Path(env.get("SCITY_PRIVATE_DIR", BACKEND_DIR.parent.parent / "scity-private"))

    def private_json(name: str, default: dict) -> dict:
        path = private_dir / name
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else default

    cap = env.get("SCITY_SPEND_CAP_YUAN", "")
    return Settings(
        ark_api_key=env.get("ARK_API_KEY", ""),
        ark_base_url=env.get("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3"),
        feishu_app_id=env.get("FEISHU_APP_ID", ""),
        feishu_app_secret=env.get("FEISHU_APP_SECRET", ""),
        database_url=env.get("SCITY_DATABASE_URL", f"sqlite:///{data_dir}/scity.db"),
        session_database_url=env.get("SCITY_SESSION_DATABASE_URL", f"sqlite+aiosqlite:///{data_dir}/sessions.db"),
        private_dir=private_dir,
        default_model=env.get("SCITY_MODEL", DEFAULT_MODEL),
        pricing=private_json("pricing.json", DEMO_PRICING),
        model_costs=private_json("model_costs.json", DEFAULT_COSTS),
        spend_cap_yuan=float(cap) if cap else None,
        demo_enroll=env.get("SCITY_DEMO_ENROLL", "1") != "0",
        web_secret=env.get("SCITY_WEB_SECRET", ""),
        upload_dir=Path(env.get("SCITY_UPLOAD_DIR", data_dir / "uploads")),
        feishu_tenant=env.get("FEISHU_TENANT", ""),
    )
