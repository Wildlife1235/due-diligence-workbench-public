"""Local test launcher for the sped-up due-diligence backend (Bailian qwen3.6-27b or local Dify)."""
import os
from pathlib import Path
os.environ["PATH"] = os.pathsep.join(dict.fromkeys(os.environ.get("PATH", "").split(os.pathsep) + ["/opt/homebrew/bin", "/usr/local/bin"]))
import sys

ROOT = Path(__file__).resolve().parent
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from ddservice.api import create_app  # noqa: E402
from ddservice.config import load  # noqa: E402
import uvicorn  # noqa: E402


def _resolve_config() -> Path:
    if len(sys.argv) >= 2 and sys.argv[1] and not sys.argv[1].startswith("-"):
        return Path(sys.argv[1]).resolve()
    env_cfg = os.environ.get("DD_CONFIG_FILE", "").strip()
    if env_cfg:
        return Path(env_cfg).resolve()
    dify_env = ROOT / "local-dify.env"
    if dify_env.exists():
        return dify_env
    return ROOT / "local-bailian.env"


def main():
    config_path = _resolve_config()
    if not config_path.exists():
        raise SystemExit(f"Missing config file: {config_path}")
    settings = load(config_path)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    print(
        f"[local-dd] config={config_path.name} profile={settings.profile} transport={settings.model_transport} "
        f"model={settings.model_id} vision={settings.vision_enabled} ocr={settings.local_ocr_engine} "
        f"rapid_table={settings.rapid_table_enabled} timeout={settings.model_timeout}s "
        f"concurrency={settings.model_concurrency} auto_apply={settings.auto_apply_model_candidates} "
        f"data_dir={settings.data_dir}",
        flush=True,
    )
    uvicorn.run(create_app(settings), host="127.0.0.1", port=8792, workers=1, access_log=False)


if __name__ == "__main__":
    main()
