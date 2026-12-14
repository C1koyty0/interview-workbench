"""在本地文件和运行时配置之间同步模型密钥。"""

import json
import os
import tempfile
from pathlib import Path

from backend.config import settings


def credential_path() -> Path:
    return settings.data_dir / "model-credential.json"


def load_credential() -> None:
    """启动时加载已保存的密钥，文件不存在时保留原配置。"""
    path = credential_path()
    if path.exists():
        settings.openai_api_key = json.loads(path.read_text(encoding="utf-8"))["credential"]


def save_credential(value: str) -> None:
    """用权限为 0600 的临时文件原子替换密钥文件，成功后再更新内存。"""
    path = credential_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".model-credential-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"credential": value}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    settings.openai_api_key = value
