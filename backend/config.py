"""从环境变量和 .env 读取配置。业务模块直接导入 settings，变量前缀为 INTERVIEW_WORKBENCH_。"""

from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="INTERVIEW_WORKBENCH_", env_file=".env", extra="ignore")

    data_dir: Path = Path("data")
    planner_agent_enabled: bool = False
    knowledge_db: Path | None = None
    database_url: str | None = None
    openai_base_url: str = "https://api.deepseek.com"
    openai_api_key: str = ""
    openai_model: str = "deepseek-flash"
    phoenix_enabled: bool = True
    phoenix_endpoint: str = "http://localhost:6006/v1/traces"

    prompt_supplier: str = "phoenix"
    phoenix_registry_url: str = "http://localhost:6006"
    phoenix_registry_key: str = Field(default="", repr=False)
    prompt_tag: str = "production"
    prompt_timeout: float = Field(default=2, gt=0, le=30)
    interview_plan_output_mode: Literal['json_object', 'json_schema'] = 'json_object'

    @field_validator('prompt_supplier')
    @classmethod
    def validate_supplier(cls, value: str) -> str:
        if value != 'phoenix':
            raise ValueError('unknown prompt supplier')
        return value

    @property
    def db_url(self) -> str:
        return self.database_url or f"sqlite:///{(self.data_dir / 'interviews.db').resolve()}"


settings = Settings()
settings.data_dir.mkdir(parents=True, exist_ok=True)
