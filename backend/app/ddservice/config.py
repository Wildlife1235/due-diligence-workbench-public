from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse
import os
import math
import re
import shutil


def resolve_tool(value: str) -> str:
    """Find configured tools under launchd as well as interactive shells."""
    found = shutil.which(value)
    if found:
        return found
    if Path(value).name != value:
        return value
    candidates = [Path("/opt/homebrew/bin") / value, Path("/usr/local/bin") / value]
    if value == "soffice":
        candidates.append(Path("/Applications/LibreOffice.app/Contents/MacOS/soffice"))
    return next((str(p) for p in candidates if p.is_file() and os.access(p, os.X_OK)), value)


@dataclass(frozen=True)
class Settings:
    profile: str = "local"
    mineru_url: str = "http://127.0.0.1:18000/file_parse"
    mineru_enabled: bool = False
    ocr_url: str = ""
    model_base_url: str = ""
    model_id: str = "qwen3.6-flash"
    model_max_tokens: int = 4096
    model_key: str = field(default="", repr=False)
    model_transport: str = "openai"  # "openai" or "dify"
    dify_workflow_url: str = ""
    dify_api_key: str = field(default="", repr=False)
    dify_fast_api_key: str = field(default="", repr=False)
    dify_vision_api_key: str = field(default="", repr=False)
    vision_enabled: bool = False
    vision_model_id: str = ""
    local_ocr_engine: str = "auto"  # "auto", "rapidocr", "apple_vision", "tesseract"
    rapid_table_enabled: bool = True
    rapid_table_model_path: str = ""
    rapidocr_threads: int = 4
    rapidocr_concurrency: int | None = None
    intranet_local_ocr: bool = False
    auto_apply_model_candidates: bool = False
    service_key: str = field(default="", repr=False)
    report_base_url: str = ""
    external_enabled: bool = False
    external_provider: str = "agentmate"
    external_dify_url: str = ""
    external_dify_api_key: str = field(default="", repr=False)
    external_dify_timeout: float = 180
    external_mock_file: Path | None = None
    external_neds_url: str = "http://10.19.189.35:6181/agent-mate/api/esb/util/get/neds/info"
    external_esb_url: str = "http://10.19.189.35:6181/agent-mate/api/esb/util/get/esb/info"
    external_year: str = ""  # Empty means the current year, never a silent 2018 fallback.
    data_dir: Path = Path("business_data")
    web_dir: Path | None = None
    timeout: float = 30
    model_timeout: float = 1200
    mineru_timeout: float = 30
    mineru_timeout_approval: str = ""
    native_concurrency: int = 2
    file_model_concurrency: int = 2
    attempts: int = 2
    ocr_concurrency: int = 2
    model_concurrency: int = 4
    mineru_concurrency: int = 2
    file_concurrency: int = 4
    task_concurrency: int = 2
    task_queue_capacity: int = 10
    single_user_gate: bool = False
    document_timeout: float = 360
    # 0 disables fixed file/page ceilings. Admission still checks free disk;
    # individual OCR/model calls retain finite timeouts.
    max_pages: int = 0
    max_task_files: int = 50
    max_bytes: int = 0
    min_free_bytes: int = 512 * 1024 * 1024
    mineru_max_bytes: int = 20 * 1024 * 1024
    soffice: str = "soffice"
    tesseract: str = "tesseract"
    pdftoppm: str = "pdftoppm"

    def __post_init__(self):
        for name in ("soffice", "tesseract", "pdftoppm"):
            object.__setattr__(self, name, resolve_tool(getattr(self, name)))
        if self.profile not in {"local", "intranet"}:
            raise ValueError("DD_PROFILE must be local or intranet")
        if self.external_provider not in {"agentmate", "dify_workflow", "dify_mock"}:
            raise ValueError("Invalid DD_EXTERNAL_PROVIDER")
        if not 10 <= self.external_dify_timeout <= 300:
            raise ValueError("DD_EXTERNAL_DIFY_TIMEOUT must be between 10 and 300 seconds")
        if self.profile == "intranet" and self.external_provider == "dify_mock":
            raise ValueError("DD_EXTERNAL_PROVIDER=dify_mock is forbidden in intranet profile")
        if self.external_enabled and self.external_provider == "dify_workflow":
            parsed = urlparse(self.external_dify_url)
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
                    or parsed.password or parsed.query or parsed.fragment or not parsed.path.endswith("/workflows/run")):
                raise ValueError("Invalid DD_EXTERNAL_DIFY_URL")
        if self.model_transport not in {"openai", "dify"}:
            raise ValueError("DD_MODEL_TRANSPORT must be openai or dify")
        if self.local_ocr_engine not in {"auto", "rapidocr", "apple_vision", "tesseract"}:
            raise ValueError("DD_LOCAL_OCR_ENGINE must be auto, rapidocr, apple_vision, or tesseract")
        if self.rapidocr_threads <= 0:
            raise ValueError("DD_RAPIDOCR_THREADS must be positive")
        if self.rapidocr_concurrency is None:
            object.__setattr__(self,'rapidocr_concurrency',max(1,min(4,(os.cpu_count() or 1)//self.rapidocr_threads)))
        elif self.rapidocr_concurrency <= 0:
            raise ValueError('DD_RAPIDOCR_CONCURRENCY must be positive')
        if self.external_year and not re.fullmatch(r"(?:19|20)\d{2}", self.external_year):
            raise ValueError("DD_EXTERNAL_YEAR must be a four-digit year")
        for url, suffix in ((self.external_neds_url, 'neds'), (self.external_esb_url, 'esb')):
            parsed = urlparse(url)
            if (parsed.scheme not in {'http', 'https'} or not parsed.hostname or
                    parsed.username or parsed.password or parsed.query or parsed.fragment or
                    parsed.path != f'/agent-mate/api/esb/util/get/{suffix}/info'):
                raise ValueError('External data must use the AgentMate service path')
        if not 1 <= self.attempts <= 3:
            raise ValueError("DD_ATTEMPTS must be 1..3")
        if self.max_task_files <= 0:
            raise ValueError("max_task_files must be positive")
        if self.task_queue_capacity < 0:
            raise ValueError("task_queue_capacity must be nonnegative")
        if self.max_pages < 0 or self.max_bytes < 0 or self.min_free_bytes < 0 or self.mineru_max_bytes < 0:
            raise ValueError("File limits must be nonnegative")
        if min(self.timeout, self.model_timeout, self.mineru_timeout,
               self.ocr_concurrency, self.model_concurrency, self.mineru_concurrency,
               self.file_concurrency, self.task_concurrency, self.document_timeout,
               self.native_concurrency, self.file_model_concurrency) <= 0:
            raise ValueError("Limits must be positive")
        if not all(math.isfinite(v) for v in (self.timeout, self.model_timeout, self.mineru_timeout, self.document_timeout)):
            raise ValueError("Timeouts must be finite")
        if self.profile == "intranet" and self.mineru_timeout > 30 and not self.mineru_timeout_approval.strip():
            raise ValueError("MinerU >30s needs recorded timeout exception reference")
        if self.model_timeout > 1200:
            raise ValueError("Model timeout must be <=1200s")
        if self.profile == "intranet" and self.timeout > 30:
            raise ValueError("Intranet model/OCR timeout must be <=30s")
        if self.profile == "local":
            for url in (self.mineru_url, self.ocr_url):
                if url and urlparse(url).hostname not in {"127.0.0.1", "localhost", "::1"}:
                    raise ValueError("Local OCR/MinerU must use loopback; no intranet fallback")
        for url in (self.mineru_url, self.ocr_url, self.model_base_url, self.dify_workflow_url):
            if url and (urlparse(url).scheme not in {"http", "https"} or not urlparse(url).netloc):
                raise ValueError("Invalid service URL")
        if "/app/" in self.model_base_url or self.model_base_url.endswith("/workflow"):
            raise ValueError("A Dify page URL is not a model API")
        if self.report_base_url:
            parsed = urlparse(self.report_base_url)
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname or
                    parsed.username or parsed.password or parsed.path not in {"", "/"} or
                    parsed.query or parsed.fragment):
                raise ValueError("DD_REPORT_BASE_URL must be a service origin")
            if self.profile == "intranet" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}:
                raise ValueError("Intranet report links cannot use loopback")


def read_env(path: Path) -> dict[str, str]:
    """Read values only. Never source a shell file or interpolate commands."""
    result = {}
    for number, line in enumerate(path.read_text().splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:]
        match = re.fullmatch(r"([A-Z][A-Z0-9_]*)=(.*)", line)
        if not match or any(s in match[2] for s in ("`", "$(", ";")):
            raise ValueError(f"Invalid configuration line {number}")
        value = match[2].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        result[match[1]] = value
    return result


def load(path: Path | None = None) -> Settings:
    env = {**(read_env(path) if path else {}), **os.environ}
    profile = env.get("DD_PROFILE", "local")
    intranet = profile == "intranet"
    mineru_timeout = float(env.get("DD_MINERU_TIMEOUT", "30"))
    if intranet and mineru_timeout > 30 and not env.get("DD_MINERU_TIMEOUT_APPROVAL", "").strip():
        raise ValueError("MinerU >30s needs recorded timeout exception reference")
    return Settings(
        profile=profile,
        mineru_enabled=env.get("DD_MINERU_ENABLED", "true" if intranet else "false").lower() == "true",
        mineru_url=env.get("DD_MINERU_URL", "http://10.20.183.10:8000/file_parse" if intranet else "http://127.0.0.1:18000/file_parse"),
        ocr_url=env.get("DD_OCR_URL", "http://10.19.189.35:6181/agent-mate/api/esb/util/ocrs/image/recognition" if intranet else ""),
        model_base_url=env.get("DD_MODEL_BASE_URL", "http://10.19.189.35:4000/v1" if intranet else ""),
        model_id=env.get("DD_MODEL_ID", "qwen3-27b" if intranet else "qwen3.6-flash"),
        model_max_tokens=int(env.get("DD_MODEL_MAX_TOKENS", "4096")),
        model_key=env.get("DD_MODEL_API_KEY", ""),
        model_transport=env.get("DD_MODEL_TRANSPORT", "openai").strip().lower(),
        dify_workflow_url=env.get("DD_DIFY_WORKFLOW_URL", "http://10.20.183.8/v1/workflows/run" if intranet else ""),
        dify_api_key=env.get("DD_DIFY_API_KEY", ""),
        dify_fast_api_key=env.get("DD_DIFY_FAST_API_KEY", ""),
        dify_vision_api_key=env.get("DD_DIFY_VISION_API_KEY", ""),
        vision_enabled=env.get("DD_VISION_ENABLED", "false").lower() == "true",
        vision_model_id=env.get("DD_VISION_MODEL_ID", ""),
        local_ocr_engine=env.get("DD_LOCAL_OCR_ENGINE", "auto").strip().lower(),
        rapid_table_enabled=env.get("DD_RAPID_TABLE_ENABLED", "true").lower() == "true",
        rapid_table_model_path=env.get("DD_RAPID_TABLE_MODEL_PATH", ""),
        rapidocr_threads=int(env.get("DD_RAPIDOCR_THREADS", "4")),
        rapidocr_concurrency=int(env['DD_RAPIDOCR_CONCURRENCY']) if 'DD_RAPIDOCR_CONCURRENCY' in env else None,
        intranet_local_ocr=env.get("DD_INTRANET_LOCAL_OCR", "false").lower() == "true",
        auto_apply_model_candidates=env.get("DD_AUTO_APPLY_MODEL_CANDIDATES", "false").lower() == "true",
        service_key=env.get("DD_SERVICE_KEY", ""),
        report_base_url=env.get("DD_REPORT_BASE_URL", ""),
        external_enabled=env.get("DD_EXTERNAL_ENABLED", "false").lower() == "true",
        external_provider=env.get("DD_EXTERNAL_PROVIDER", "agentmate").strip().lower(),
        external_dify_url=env.get("DD_EXTERNAL_DIFY_URL", ""),
        external_dify_api_key=env.get("DD_EXTERNAL_DIFY_API_KEY", ""),
        external_dify_timeout=float(env.get("DD_EXTERNAL_DIFY_TIMEOUT", "180")),
        external_mock_file=Path(env["DD_EXTERNAL_MOCK_FILE"]).resolve() if env.get("DD_EXTERNAL_MOCK_FILE") else None,
        external_neds_url=env.get("DD_EXTERNAL_NEDS_URL", Settings.external_neds_url),
        external_esb_url=env.get("DD_EXTERNAL_ESB_URL", Settings.external_esb_url),
        external_year=env.get("DD_EXTERNAL_YEAR", ""),
        data_dir=Path(env.get("DD_DATA_DIR", "business_data")).resolve(),
        web_dir=Path(env['DD_WEB_DIR']).resolve() if env.get('DD_WEB_DIR') else None,
        timeout=float(env.get("DD_TIMEOUT", "30")), model_timeout=float(env.get("DD_MODEL_TIMEOUT", "1200")), mineru_timeout=mineru_timeout,
        mineru_timeout_approval=env.get("DD_MINERU_TIMEOUT_APPROVAL", ""),
        native_concurrency=int(env.get("DD_NATIVE_CONCURRENCY", "2")),
        file_model_concurrency=int(env.get("DD_FILE_MODEL_CONCURRENCY", "2")),
        attempts=int(env.get("DD_ATTEMPTS", "2")),
        ocr_concurrency=int(env.get("DD_OCR_CONCURRENCY", "2")),
        model_concurrency=int(env.get("DD_MODEL_CONCURRENCY", "4")),
        mineru_concurrency=int(env.get("DD_MINERU_CONCURRENCY", "2")),
        file_concurrency=int(env.get("DD_FILE_CONCURRENCY", "4")),
        task_concurrency=int(env.get("DD_TASK_CONCURRENCY", "2")),
        task_queue_capacity=int(env.get("DD_TASK_QUEUE_CAPACITY", "10")),
        single_user_gate=env.get("DD_SINGLE_USER_GATE", "false").lower() == "true",
        document_timeout=float(env.get("DD_DOCUMENT_TIMEOUT", "360")),
        max_pages=int(env.get("DD_MAX_PAGES", "0")),
        max_task_files=int(env.get("DD_MAX_TASK_FILES", "50")),
        max_bytes=int(env.get("DD_MAX_BYTES", "0")),
        min_free_bytes=int(env.get("DD_MIN_FREE_BYTES", str(512 * 1024 * 1024))),
        mineru_max_bytes=int(env.get("DD_MINERU_MAX_BYTES", str(20 * 1024 * 1024))),
        soffice=env.get("DD_SOFFICE", "soffice"),
        tesseract=env.get("DD_TESSERACT", "tesseract"), pdftoppm=env.get("DD_PDFTOPPM", "pdftoppm"),
    )
