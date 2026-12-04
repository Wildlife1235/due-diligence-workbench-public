import asyncio
import base64
from contextvars import ContextVar
from datetime import datetime
import os
import uuid
from contextlib import asynccontextmanager
import json
import re
import time
from pathlib import Path
from typing import Any

import httpx
from .config import Settings
from .contracts import CapabilityError


material_trace = ContextVar("material_trace", default="unscoped")


class AdaptiveModelSlots:
    """Work-conserving fair admission; running requests are never cancelled."""
    def __init__(self, total: int):
        self.total = total
        self.condition = asyncio.Condition()
        self.in_use = {}
        self.waiting = {}

    async def register(self):
        token = object()
        async with self.condition:
            self.in_use[token] = 0
            self.waiting[token] = 0
        return token

    async def unregister(self, token):
        async with self.condition:
            await self.condition.wait_for(lambda: self.in_use.get(token, 0) == 0
                                          and self.waiting.get(token, 0) == 0)
            self.in_use.pop(token, None)
            self.waiting.pop(token, None)
            self.condition.notify_all()

    async def acquire(self, token):
        async with self.condition:
            self.waiting[token] += 1
            try:
                def available():
                    ready = [key for key in self.in_use if self.waiting[key]]
                    chosen = min(ready, key=self.in_use.get) if ready else None
                    return sum(self.in_use.values()) < self.total and chosen is token
                await self.condition.wait_for(available)
                # Move to the end so equal occupancy rotates across files.
                self.in_use[token] = self.in_use.pop(token) + 1
            finally:
                self.waiting[token] -= 1
                self.condition.notify_all()

    async def release(self, token):
        async with self.condition:
            self.in_use[token] -= 1
            self.condition.notify_all()


def strict_json(text: str) -> dict:
    cleaned = re.sub(r"<think\b[^>]*>.*?</think\s*>", "", text, flags=re.S | re.I).strip()
    if re.search(r"</?think\b", cleaned, re.I):
        raise CapabilityError("unclosed_thinking_block")
    if cleaned.startswith("```"):
        m = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", cleaned, re.S)
        if not m:
            raise CapabilityError("invalid_json_fence")
        cleaned = m[1]
    def pairs(items):
        d = {}
        for key, value in items:
            if key in d:
                raise CapabilityError("duplicate_json_key")
            d[key] = value
        return d
    def nonfinite(_):
        raise CapabilityError("nonfinite_number")
    try:
        result = json.loads(cleaned, object_pairs_hook=pairs, parse_constant=nonfinite)
    except (ValueError, TypeError) as e:
        raise CapabilityError("invalid_model_json") from e
    if not isinstance(result, dict):
        raise CapabilityError("expected_json_object")
    return result


class Clients:
    def __init__(self, settings: Settings, transport=None):
        self.settings = settings
        self.http = httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False,
                                     limits=httpx.Limits(
                                         max_connections=settings.model_concurrency + settings.ocr_concurrency + settings.mineru_concurrency,
                                         max_keepalive_connections=settings.model_concurrency + settings.ocr_concurrency + settings.mineru_concurrency))
        self.ocr_limit = asyncio.Semaphore(settings.ocr_concurrency)
        self.model_limit = asyncio.Semaphore(settings.model_concurrency)
        self.adaptive_model_slots = AdaptiveModelSlots(settings.model_concurrency)
        self.mineru_limit = asyncio.Semaphore(settings.mineru_concurrency)
        self._mineru_unavailable_until = 0.0

    def metric(self, event, **values):
        """No credentials, URLs, file names, source text or model content in metrics."""
        if not self.settings.data_dir.is_absolute():return
        try:
            folder=self.settings.data_dir / 'runtime' / 'request_metrics'
            folder.mkdir(parents=True,exist_ok=True,mode=0o700)
            path=folder / (datetime.now().strftime('%Y-%m-%d')+'.jsonl')
            if path.exists() and path.stat().st_size >= 100 * 1024 * 1024:return
            data={'at':time.time(),'event':event,'material':material_trace.get(),**values}
            line=(json.dumps(data,ensure_ascii=False,separators=(',',':'))+'\n').encode()
            fd=os.open(path,os.O_WRONLY|os.O_APPEND|os.O_CREAT,0o600)
            try:os.write(fd,line)
            finally:os.close(fd)
        except (OSError,TypeError,ValueError):
            # Logging must never turn a successful business request into a failure.
            pass

    async def close(self):
        await self.http.aclose()

    async def start_extraction_scope(self):
        return await self.adaptive_model_slots.register()

    async def finish_extraction_scope(self, token):
        await self.adaptive_model_slots.unregister(token)

    @asynccontextmanager
    async def extraction_slot(self, token):
        began=time.monotonic()
        await self.adaptive_model_slots.acquire(token)
        self.metric("extraction_queue",seconds=round(time.monotonic()-began,4))
        try:
            yield
        finally:
            await self.adaptive_model_slots.release(token)

    async def post(self, url, *, timeout=None, attempts=None, ok_statuses=(200,), **kwargs):
        attempt_limit = min(3, attempts or self.settings.attempts)
        request_id=uuid.uuid4().hex
        kind='model' if url.endswith('/chat/completions') else 'ocr' if url==self.settings.ocr_url else 'mineru' if url==self.settings.mineru_url else 'other'
        for attempt in range(attempt_limit):
            began=time.monotonic();info={'request_id':request_id,'kind':kind,'attempt':attempt+1,
                'attempt_limit':attempt_limit,'timeout_seconds':timeout or self.settings.timeout}
            body=None;error=None;retry=False
            timings={}
            async def trace(event, data):
                # HTTP headers timing is TTFB, never label it model TTFT.
                if event.endswith('connect_tcp.complete'):timings['connect_seconds']=round(time.monotonic()-began,4)
                if event.endswith('receive_response_headers.complete'):timings['http_headers_seconds']=round(time.monotonic()-began,4)
            try:
                async with asyncio.timeout(timeout or self.settings.timeout):
                    response=await self.http.post(url,timeout=timeout or self.settings.timeout,
                        extensions={'trace':trace},**kwargs)
                info['http_status']=response.status_code
                retry=response.status_code in {429,502,503,504} and attempt+1<attempt_limit
                if response.status_code not in ok_statuses:
                    error=CapabilityError(f'upstream_http_{response.status_code}')
                else:
                    try:body=response.json()
                    except ValueError as exc:error=CapabilityError('upstream_invalid_json');error.__cause__=exc
                    if error is None and not isinstance(body,dict):error=CapabilityError('upstream_expected_object')
                    if error is None and kind=='model':
                        usage=body.get('usage') or {};choices=body.get('choices');choice=choices[0] if isinstance(choices,list) and choices else {}
                        if isinstance(usage,dict):info['usage']={k:usage.get(k) if type(usage.get(k)) is int else None for k in ('prompt_tokens','completion_tokens','total_tokens')}
                        if isinstance(choice,dict):info['finish_reason']=choice.get('finish_reason') if choice.get('finish_reason') in {'stop','length'} else 'other'
            except (httpx.TransportError,TimeoutError) as exc:
                info['transport_error']=type(exc).__name__
                error=CapabilityError('upstream_network_or_timeout');error.__cause__=exc
                retry=attempt+1<attempt_limit
            except asyncio.CancelledError:
                info['status']='cancelled'
                raise
            finally:
                info.update(timings)
                info.setdefault('status','retry' if retry else 'failed' if error else 'received')
                if error:info['error_code']=str(error)
                info['wire_seconds']=round(time.monotonic()-began,4)
                payload=kwargs.get('json') or {}
                if kind=='model' and isinstance(payload,dict):
                    info['input_chars']=sum(len(str(m.get('content',''))) for m in payload.get('messages',[]) if isinstance(m,dict))
                    info['max_tokens']=payload.get('max_tokens')
                self.metric('request_attempt',**info)
            if retry:
                await asyncio.sleep(0.2*2**attempt)
                continue
            if error:raise error
            return body
        raise CapabilityError('attempts_exhausted')

    async def ocr(self, image: bytes, filename="page.png") -> str:
        if self.settings.profile != "intranet" or not self.settings.ocr_url:
            raise CapabilityError("agentmate_disabled_in_local_profile")
        # The extension is untrusted; AMMS008 must receive the actual image format.
        if image.startswith(b"\x89PNG\r\n\x1a\n"):
            mime, suffix = "image/png", ".png"
        elif image.startswith(b"\xff\xd8\xff"):
            mime, suffix = "image/jpeg", ".jpg"
        else:
            raise CapabilityError("invalid_image_signature")
        async with self.ocr_limit:
            body = await self.post(self.settings.ocr_url,
                files={"file": (Path(filename).stem + suffix, image, mime)})
        if body.get("code") != 200 or not isinstance(body.get("data"), dict):
            raise CapabilityError("ocr_business_error")
        items = body["data"].get("result")
        if not isinstance(items, list):
            raise CapabilityError("ocr_invalid_result")
        text = "\n".join(i["words"] for i in items if isinstance(i, dict) and isinstance(i.get("words"), str)).strip()
        if not text:
            raise CapabilityError("ocr_empty_result")
        return text

    async def mineru(self, content: bytes, filename: str) -> tuple[str, list]:
        if not self.settings.mineru_url:
            raise CapabilityError("mineru_not_configured")
        async with self.mineru_limit:
            if time.monotonic() < self._mineru_unavailable_until:
                raise CapabilityError("mineru_cooling_down")
            try:
                # A timed-out parse can still be running upstream. Resubmission
                # duplicates expensive work; let the parser fall back once.
                body = await self.post(self.settings.mineru_url, timeout=self.settings.mineru_timeout, attempts=1,
                    files={"files": (filename, content, "application/pdf")},
                    data={"parse_method": "auto", "return_md": "true", "return_content_list": "true",
                          "lang_list": "ch", "backend": "pipeline", "formula_enable": "false",
                          "table_enable": "true", "return_images": "false", "return_model_output": "false",
                          "return_middle_json": "false"})
            except CapabilityError as exc:
                if str(exc) in {"upstream_network_or_timeout", "upstream_http_429", "upstream_http_502", "upstream_http_503", "upstream_http_504"}:
                    self._mineru_unavailable_until = time.monotonic() + 30
                raise
        results = body.get("results")
        if not isinstance(results, dict) or len(results) != 1:
            raise CapabilityError("mineru_ambiguous_results")
        key, result = next(iter(results.items()))
        if key not in {filename, Path(filename).stem} or not isinstance(result, dict):
            raise CapabilityError("mineru_file_mismatch")
        md = result.get("md_content")
        if not isinstance(md, str) or not md.strip():
            raise CapabilityError("mineru_empty_markdown")
        items = result.get("content_list", [])
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except ValueError as e:
                raise CapabilityError("mineru_invalid_content_list") from e
        if not isinstance(items, list):
            raise CapabilityError("mineru_invalid_content_list")
        return md, items

    async def _model_dify(self, system: str, user: str, *, timeout=None, attempts=None,
                          max_tokens=None) -> dict[str, Any]:
        s = self.settings
        url = (s.dify_workflow_url or "").strip()
        is_fast = (max_tokens is not None and max_tokens <= 256)
        api_key = (s.dify_fast_api_key or s.dify_api_key) if is_fast else s.dify_api_key
        if not url or not api_key:
            raise CapabilityError("dify_credentials_not_configured")
        if len(system) > 12000 or len(user) > 48000:
            raise CapabilityError("dify_prompt_exceeds_input_limit")
        attempt_limit = min(3, max(1, attempts or s.attempts))
        last_error: CapabilityError | None = None
        for attempt in range(attempt_limit):
            trace = "dd-" + uuid.uuid4().hex
            payload = {
                "inputs": {"trace_id": trace, "system_prompt": system, "user_prompt": user},
                "response_mode": "blocking",
                "user": trace,
            }
            queued = time.monotonic()
            try:
                async with self.model_limit:
                    self.metric("model_queue", seconds=round(time.monotonic() - queued, 4),
                                transport="dify", tier="fast" if is_fast else "main")
                    body = await self.post(
                        url,
                        timeout=timeout if timeout is not None else s.model_timeout,
                        attempts=1,
                        headers={"Authorization": f"Bearer {api_key}"},
                        json=payload,
                    )
                data = body.get("data")
                run_id = body.get("workflow_run_id") or (data.get("id") if isinstance(data, dict) else None)
                dify_status = data.get("status") if isinstance(data, dict) else None
                if not isinstance(data, dict) or dify_status != "succeeded":
                    self.metric("dify_workflow_error", workflow_run_id=run_id, dify_status=dify_status,
                                attempt=attempt + 1, tier="fast" if is_fast else "main")
                    raise CapabilityError("dify_workflow_not_succeeded")
                outputs = data.get("outputs")
                if not isinstance(outputs, dict) or outputs.get("trace_id") != trace or outputs.get("parse_status") != "ok":
                    self.metric("dify_output_error", workflow_run_id=run_id,
                                parse_status=outputs.get("parse_status") if isinstance(outputs, dict) else None)
                    raise CapabilityError("dify_output_invalid")
                return strict_json(outputs.get("result_json", ""))
            except CapabilityError as exc:
                last_error = exc
                retryable = str(exc) in {
                    "dify_workflow_not_succeeded", "dify_output_invalid", "invalid_model_json",
                    "unclosed_thinking_block", "upstream_network_or_timeout",
                    "upstream_http_429", "upstream_http_502", "upstream_http_503", "upstream_http_504",
                }
                if not retryable or attempt + 1 >= attempt_limit:
                    raise
                await asyncio.sleep(0.3 * (2 ** attempt))
        raise last_error or CapabilityError("attempts_exhausted")

    async def model(self, system: str, user: str, *, timeout=None, attempts=None,
                    max_tokens=None) -> dict[str, Any]:
        s = self.settings
        if s.model_transport == "dify":
            return await self._model_dify(system, user, timeout=timeout, attempts=attempts, max_tokens=max_tokens)
        if not s.model_base_url or not s.model_key:
            raise CapabilityError("model_credentials_not_configured")
        base = s.model_base_url.rstrip("/")
        url = base if base.endswith("/chat/completions") else base + "/chat/completions"
        queued=time.monotonic()
        async with self.model_limit:
            self.metric("model_queue",seconds=round(time.monotonic()-queued,4))
            body = await self.post(url, timeout=timeout if timeout is not None else s.model_timeout, attempts=attempts,
                headers={"Authorization": f"Bearer {s.model_key}"},
                json={"model": s.model_id, "temperature": 0,
                      "max_tokens": max_tokens or s.model_max_tokens, "enable_thinking": False,
                      "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise CapabilityError("model_missing_choices")
        choice = choices[0]
        if choice.get("finish_reason") == "length":
            raise CapabilityError("model_output_truncated")
        message = choice.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise CapabilityError("model_empty_content")
        return strict_json(content)

    @staticmethod
    def _detect_image_mime(image_bytes: bytes) -> tuple[str, str]:
        if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png", ".png"
        if image_bytes.startswith(b"\xff\xd8\xff"):
            return "image/jpeg", ".jpg"
        if image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
            return "image/webp", ".webp"
        raise CapabilityError("invalid_image_signature")

    async def _model_vision_dify(self, system: str, user: str, image_bytes: bytes, filename: str,
                                 *, timeout=None, attempts=None) -> dict[str, Any]:
        s = self.settings
        run_url = (s.dify_workflow_url or "").strip()
        api_key = (s.dify_vision_api_key or "").strip()
        if not run_url or not api_key:
            raise CapabilityError("dify_vision_credentials_not_configured")
        mime, suffix = self._detect_image_mime(image_bytes)
        upload_url = re.sub(r"/workflows/run/?$", "/files/upload", run_url)
        attempt_limit = min(3, max(1, attempts or s.attempts))
        last_error: CapabilityError | None = None
        for attempt in range(attempt_limit):
            trace = "ddv-" + uuid.uuid4().hex
            queued = time.monotonic()
            try:
                async with self.model_limit:
                    self.metric("model_queue", seconds=round(time.monotonic() - queued, 4),
                                transport="dify", tier="vision")
                    up_body = await self.post(
                        upload_url,
                        timeout=min(30.0, timeout if timeout is not None else s.model_timeout),
                        attempts=1,
                        ok_statuses=(200, 201),
                        headers={"Authorization": f"Bearer {api_key}"},
                        files={"file": (Path(filename).stem + suffix, image_bytes, mime)},
                        data={"user": trace},
                    )
                    upload_id = up_body.get("id")
                    if not isinstance(upload_id, str) or not upload_id:
                        raise CapabilityError("dify_upload_missing_id")
                    payload = {
                        "inputs": {
                            "trace_id": trace,
                            "system_prompt": system,
                            "user_prompt": user,
                            "image_file": {
                                "type": "image",
                                "transfer_method": "local_file",
                                "upload_file_id": upload_id,
                            },
                        },
                        "response_mode": "blocking",
                        "user": trace,
                    }
                    body = await self.post(
                        run_url,
                        timeout=timeout if timeout is not None else s.model_timeout,
                        attempts=1,
                        headers={"Authorization": f"Bearer {api_key}"},
                        json=payload,
                    )
                data = body.get("data")
                dify_status = data.get("status") if isinstance(data, dict) else None
                if not isinstance(data, dict) or dify_status != "succeeded":
                    raise CapabilityError("dify_workflow_not_succeeded")
                outputs = data.get("outputs")
                if not isinstance(outputs, dict) or outputs.get("trace_id") != trace or outputs.get("parse_status") != "ok":
                    raise CapabilityError("dify_output_invalid")
                return strict_json(outputs.get("result_json", ""))
            except CapabilityError as exc:
                last_error = exc
                retryable = str(exc) in {
                    "dify_workflow_not_succeeded", "dify_output_invalid", "invalid_model_json",
                    "unclosed_thinking_block", "upstream_network_or_timeout",
                    "upstream_http_429", "upstream_http_502", "upstream_http_503", "upstream_http_504",
                }
                if not retryable or attempt + 1 >= attempt_limit:
                    raise
                await asyncio.sleep(0.3 * (2 ** attempt))
        raise last_error or CapabilityError("attempts_exhausted")

    async def model_vision(self, system: str, user: str, image_bytes: bytes, filename: str = "image.png",
                           *, timeout=None, attempts=None, max_tokens=None) -> dict[str, Any]:
        """Multimodal direct-read channel for red-stamp/handwritten/skewed scans (Qwen3.6-27B)."""
        s = self.settings
        if s.model_transport == "dify":
            return await self._model_vision_dify(system, user, image_bytes, filename,
                                                 timeout=timeout, attempts=attempts)
        if not s.model_base_url or not s.model_key:
            raise CapabilityError("model_credentials_not_configured")
        mime, _ = self._detect_image_mime(image_bytes)
        b64 = base64.b64encode(image_bytes).decode("ascii")
        base = s.model_base_url.rstrip("/")
        url = base if base.endswith("/chat/completions") else base + "/chat/completions"
        model_id = (s.vision_model_id or s.model_id).strip()
        queued = time.monotonic()
        async with self.model_limit:
            self.metric("model_queue", seconds=round(time.monotonic() - queued, 4), tier="vision")
            body = await self.post(
                url,
                timeout=timeout if timeout is not None else s.model_timeout,
                attempts=attempts,
                headers={"Authorization": f"Bearer {s.model_key}"},
                json={
                    "model": model_id,
                    "temperature": 0,
                    "max_tokens": max_tokens or min(2048, s.model_max_tokens),
                    "enable_thinking": False,
                    "messages": [
                        {"role": "system", "content": system},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": user},
                                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                            ],
                        },
                    ],
                },
            )
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise CapabilityError("model_missing_choices")
        choice = choices[0]
        if choice.get("finish_reason") == "length":
            raise CapabilityError("model_output_truncated")
        message = choice.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise CapabilityError("model_empty_content")
        return strict_json(content)
