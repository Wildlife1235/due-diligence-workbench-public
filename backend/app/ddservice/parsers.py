import asyncio
import csv
import hashlib
import io
import os
import uuid
import json
import shutil
import time
import tempfile
import sys
import importlib.util
import re
from contextlib import asynccontextmanager
from contextvars import ContextVar
from functools import wraps
from html.parser import HTMLParser
from pathlib import Path

from .clients import Clients
from .config import Settings
from .contracts import Block, CapabilityError, ParsedDocument


class _TableText(HTMLParser):
    def __init__(self):
        super().__init__();self.rows=[];self.row=[];self.cell=[];self.in_cell=False
    def handle_starttag(self,tag,attrs):
        if tag in {'td','th'}:self.in_cell=True;self.cell=[]
    def handle_data(self,data):
        if self.in_cell:self.cell.append(data)
    def handle_endtag(self,tag):
        if tag in {'td','th'}:
            self.row.append(' '.join(''.join(self.cell).split()));self.in_cell=False
        elif tag=='tr' and self.row:
            self.rows.append(' | '.join(self.row));self.row=[]


def table_text(value: str) -> str:
    if '<tr' not in value.lower():return value
    parser=_TableText();parser.feed(value)
    return '\n'.join(parser.rows) or re.sub(r'<[^>]+>',' ',value)


def usable_text(value: str) -> bool:
    clean=''.join(value.split())
    if len(clean)<20 or value.count('\ufffd')>max(2,len(value)//50):return False
    language=sum(c.isalpha() or '\u4e00'<=c<='\u9fff' for c in clean)
    if language<8:return False
    if language/len(clean)>=.18:return True
    digits=sum(c.isdigit() for c in clean)
    return digits>=20 and (language+digits)/len(clean)>=.65


def mineru_item_text(item: dict) -> str:
    raw=item.get('text') or item.get('table_body') or ''
    return table_text(raw).strip() if isinstance(raw,str) else ''


async def command(*args: str, timeout: float):
    try:
        proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except FileNotFoundError as e:
        raise CapabilityError("local_tool_missing") from e
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except BaseException:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        raise
    if proc.returncode:
        raise CapabilityError("local_tool_failed")
    return out.decode("utf-8", errors="replace")


async def command_with_stderr(*args: str, timeout: float) -> tuple[str, str]:
    """Run a local diagnostic command and keep both streams.

    ImageMagick writes connected-component details to stderr even when it
    succeeds, so the ordinary command helper cannot be used for that probe.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except FileNotFoundError as e:
        raise CapabilityError("local_tool_missing") from e
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except BaseException:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        raise
    if proc.returncode:
        raise CapabilityError("local_tool_failed")
    return out.decode("utf-8", errors="replace"), err.decode("utf-8", errors="replace")


_DEFAULT_COMMAND = command

_parse_waits=ContextVar('parse_waits',default=None)

@asynccontextmanager
async def _timed_limit(semaphore):
    started=time.monotonic()
    await semaphore.acquire()
    ended=time.monotonic()
    waits=_parse_waits.get()
    if waits is not None:waits.append((started,ended))
    try:yield
    finally:semaphore.release()

def _record_parse_wait(function):
    @wraps(function)
    async def wrapped(*args,**kwargs):
        intervals=[];token=_parse_waits.set(intervals);started=time.monotonic()
        try:
            doc=await function(*args,**kwargs)
            elapsed=time.monotonic()-started
            # Merge overlapping page waits; the result is wall time, not a sum
            # of parallel workers' queue times. Other pages can still execute.
            end=started;wait=0.0
            for begin,finish in sorted(intervals):
                wait+=max(0,finish-max(begin,end));end=max(end,finish)
            doc.timings['parse_wait_seconds']=round(min(elapsed,wait),3)
            doc.timings['parse_exec_seconds']=round(max(0,elapsed-wait),3)
            return doc
        finally:_parse_waits.reset(token)
    return wrapped


class Parser:
    def __init__(self, settings: Settings, clients: Clients):
        self.s = settings
        self.clients = clients
        self.local_limit = asyncio.Semaphore(settings.ocr_concurrency)
        self.vision_limit = asyncio.Semaphore(max(8, settings.ocr_concurrency))
        self.rapid_limit = asyncio.Semaphore(settings.rapidocr_concurrency)
        self.table_limit = asyncio.Semaphore(max(2, settings.rapidocr_concurrency))
        # Physical stages (render_limit, vision_limit, rapid_limit, local_limit) bound
        # concurrency independently so slow CPU RapidOCR pages never head-of-line block ANE Vision.
        self.page_limit = asyncio.Semaphore(max(64, settings.ocr_concurrency * 12))
        self.render_limit = asyncio.Semaphore(6)
        self.native_limit = asyncio.Semaphore(settings.native_concurrency)
        self.office_limit = asyncio.Semaphore(1)
        self._vision_compile_lock = asyncio.Lock()
        self._vision_executable: Path | None = None
        self._vision_checked: bool = False

    async def _vision_command(self) -> Path | None:
        """Locate or compile the macOS Vision helper once per process.

        Caches both success and failure so an unlicensed Xcode toolchain never
        retries ``xcrun swiftc`` on every scanned page.
        """
        if self._vision_checked:
            if self._vision_executable and self._vision_executable.exists():
                return self._vision_executable
            return None
        async with self._vision_compile_lock:
            if self._vision_checked:
                if self._vision_executable and self._vision_executable.exists():
                    return self._vision_executable
                return None
            env_bin = os.environ.get("DD_VISION_OCR_BIN", "").strip()
            if env_bin:
                cand = Path(env_bin)
                if cand.exists() and os.access(cand, os.X_OK):
                    self._vision_executable = cand
                    self._vision_checked = True
                    return cand
            source = Path(__file__).with_name("vision_ocr.swift")
            target_dir = self.s.data_dir / "tools"
            target = target_dir / "vision-ocr"
            bundled = Path(__file__).with_name("vision-ocr")
            if target.exists() and os.access(target, os.X_OK):
                if not source.exists() or target.stat().st_mtime >= source.stat().st_mtime:
                    self._vision_executable = target
                    self._vision_checked = True
                    return target
            if source.exists() and shutil.which("xcrun"):
                target_dir.mkdir(parents=True, exist_ok=True)
                temporary = target.with_name("vision-ocr.tmp")
                try:
                    await command("xcrun", "swiftc", "-O", str(source), "-o", str(temporary), timeout=max(60, self.s.timeout))
                    temporary.replace(target)
                    target.chmod(0o700)
                    self._vision_executable = target
                    self._vision_checked = True
                    return target
                except (CapabilityError, TimeoutError, OSError):
                    pass
            # Fall back to an existing precompiled binary if swiftc is unavailable (e.g. Xcode license prompt).
            for fallback in (target, bundled):
                if fallback.exists() and os.access(fallback, os.X_OK):
                    self._vision_executable = fallback
                    self._vision_checked = True
                    return fallback
            self._vision_checked = True
            return None

    @staticmethod
    def _ocr_score(value: str) -> int:
        return sum(c.isalnum() or '\u4e00' <= c <= '\u9fff' for c in value) - 5 * value.count('\ufffd')

    async def _document_roi(self, path: Path) -> Path | None:
        """Locate large document/card regions on a weak whole-page scan.

        Many supplied ID and marriage scans place a small card on a large white
        sheet. Whole-page Tesseract sees only a handful of characters. This
        probe works on a 25% binary thumbnail, selects large dark rectangular
        components, then crops their union from the original without altering
        the uploaded file.
        """
        if not shutil.which("magick"):
            return None
        try:
            size, _ = await command_with_stderr(
                "magick", "identify", "-format", "%w %h", str(path), timeout=self.s.timeout
            )
            width, height = (int(x) for x in size.strip().split())
            _, details = await command_with_stderr(
                "magick", str(path), "-resize", "25%", "-colorspace", "gray", "-threshold", "88%",
                "-define", "connected-components:verbose=true", "-connected-components", "8", "null:",
                timeout=self.s.timeout,
            )
        except (CapabilityError, TimeoutError, ValueError):
            return None
        thumb_w=max(1,round(width*.25));thumb_h=max(1,round(height*.25));total=thumb_w*thumb_h
        regions=[]
        pattern=re.compile(r"\s*\d+:\s+(\d+)x(\d+)\+(\d+)\+(\d+).*?\s(\d+)\s+gray\(0\)")
        for line in details.splitlines():
            match=pattern.match(line)
            if not match:
                continue
            w,h,x,y,area=(int(v) for v in match.groups())
            if area < total*.025 or w < thumb_w*.22 or h < thumb_h*.08:
                continue
            if w > thumb_w*.96 and h > thumb_h*.96:
                continue
            regions.append((x,y,x+w,y+h))
        if not regions:
            return None
        x1=min(r[0] for r in regions);y1=min(r[1] for r in regions)
        x2=max(r[2] for r in regions);y2=max(r[3] for r in regions)
        scale=4;padding_x=max(8,round(width*.025));padding_y=max(8,round(height*.025))
        left=max(0,x1*scale-padding_x);top=max(0,y1*scale-padding_y)
        right=min(width,x2*scale+padding_x);bottom=min(height,y2*scale+padding_y)
        crop_w=right-left;crop_h=bottom-top
        if crop_w < width*.2 or crop_h < height*.12:
            return None
        target=path.with_name(path.stem+"-ocr-roi.png")
        try:
            await command(
                "magick", str(path), "-crop", f"{crop_w}x{crop_h}+{left}+{top}", "+repage",
                "-resize", "180%", "-colorspace", "Gray", "-contrast-stretch", "1%x1%",
                "-sharpen", "0x1", str(target), timeout=self.s.timeout,
            )
        except (CapabilityError, TimeoutError):
            return None
        return target if target.exists() else None

    async def _image_rapidocr(self, path: Path) -> tuple[str, str] | None:
        """Offline cross-platform CPU OCR + table structure via RapidOCR + RapidTable."""
        from .rapid_ocr import rapidocr_available, recognize_boxes, recover_table_text
        if not rapidocr_available():
            return None
        try:
            boxes, img_bytes, (width, height) = await asyncio.to_thread(
                recognize_boxes, path, threads=self.s.rapidocr_threads
            )
            if not boxes:
                return None
            text = "\n".join(b["text"] for b in boxes)
            from .ocr_tables import financial_text, shareholder_text

            async def recognize_crop(source: Path):
                crop_boxes, _, _ = await asyncio.to_thread(
                    recognize_boxes, source, threads=self.s.rapidocr_threads
                )
                return crop_boxes

            layout = await financial_text(path, boxes, recognize_crop, skip_crops=True)
            if layout:
                return layout, "rapid_ocr_table_v2"
            share = shareholder_text(path, boxes)
            if share:
                return share, "rapid_ocr_shareholders_v2"
            if self.s.rapid_table_enabled:
                table_layout = await asyncio.to_thread(
                    recover_table_text,
                    img_bytes,
                    boxes,
                    width=width,
                    height=height,
                    model_path=self.s.rapid_table_model_path,
                    threads=self.s.rapidocr_threads,
                )
                if table_layout:
                    return table_layout, "rapid_table_v1"
            if usable_text(text):
                return text.strip(), "rapidocr"
        except Exception:
            return None
        return None

    @staticmethod
    def _vision_boxes_confident(boxes: list[dict], text: str) -> bool:
        """Gate macOS Vision output: keep ANE speed for printed narrative/contracts/resolutions,
        while routing high-precision financial statements, payroll tables, and stamped certificates
        to PP-OCRv4 RapidOCR for zero character-level regression.
        """
        if not boxes or not usable_text(text):
            return False
        head = text[:500]
        # Financial reports and tight-column payroll tables require PP-OCRv4 precision
        # (a single Vision typo like 资产->贤产 drops balance-sheet columns).
        if re.search(
            r"资产负债表|利润表|损益表|现金流量表|"
            r"工资表|薪酬表|工资发放|应发工资|实发工资",
            head,
        ):
            return False
        # Stamped identity/property certificates also benefit from PP-OCRv4, EXCEPT when
        # these words merely appear inside a printed contract, resolution, charter, or UI form.
        if re.search(r"营业执照|居民身份证|不动产权|结婚证|常住人口登记卡|户口簿", head):
            is_prose_or_form = bool(re.search(
                r"合同|协议|决议|章程|担保|保证|甲方|乙方|请输入|请选择|第[一二三四五六七八九十]条|条款",
                text[:800],
            ))
            if not is_prose_or_form:
                return False
        confs = [float(b.get("confidence", 0.0)) for b in boxes]
        avg_conf = sum(confs) / len(confs)
        low_ratio = sum(1 for c in confs if c < 0.5) / len(confs)
        if avg_conf < 0.55 or low_ratio > 0.35:
            return False
        return True

    @staticmethod
    def _needs_rotation(text: str) -> bool:
        identity = re.search(r'(?<!\d)\d{17}[0-9Xx](?!\d)|公民身份号码', text)
        return not usable_text(text) or bool(identity and ('姓名' not in text or '性别' not in text))

    async def _rotate_ocr(self, path: Path, original: tuple[str, str] | None = None):
        from PIL import Image
        text = original[0] if original else ''
        if not self._needs_rotation(text):
            return original
        identity = bool(re.search(r'(?<!\d)\d{17}[0-9Xx](?!\d)|公民身份号码', text))
        def score(value):
            anchors = ('姓名', '公民身份号码', '居民身份证', '性别', '常住人口登记', '结婚证', '营业执照')
            return sum('\u3400' <= c <= '\u9fff' for c in value) + 12 * sum(a in value for a in anchors)
        def rank(value):
            complete = '姓名' in value and ('公民身份号码' in value or bool(re.search(r'(?<!\d)\d{17}[0-9Xx](?!\d)', value)))
            return (int(identity and complete), score(value))
        best = original
        try:
            with Image.open(path) as image:
                for angle in (90, 180, 270):
                    with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as tmp:
                        rotated = Path(tmp.name)
                    try:
                        image.rotate(angle, expand=True).save(rotated)
                        async with _timed_limit(self.rapid_limit):
                            candidate = await self._image_rapidocr(rotated)
                        if not candidate:
                            vision = await self._vision_command()
                            if vision:
                                try:
                                    async with _timed_limit(self.vision_limit):
                                        boxes = json.loads(await command(str(vision), str(rotated), '--json', timeout=self.s.timeout))
                                    candidate = ('\n'.join(b['text'] for b in boxes), 'apple_vision')
                                except (CapabilityError, TimeoutError, ValueError):
                                    pass
                        if candidate and usable_text(candidate[0]) and rank(candidate[0]) > rank(best[0] if best else ''):
                            best = (candidate[0], f'{candidate[1]}_rot{angle}')
                    finally:
                        rotated.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
        return best

    async def image(self, path: Path) -> tuple[str, str]:
        if self.s.profile == "intranet" and not self.s.intranet_local_ocr:
            return await self.clients.ocr(path.read_bytes(), path.name), "agentmate_ocr"
        engine = self.s.local_ocr_engine
        if engine == "rapidocr":
            async with _timed_limit(self.rapid_limit):
                rapid = await self._image_rapidocr(path)
            if rapid:
                return await self._rotate_ocr(path, rapid)
        # macOS Vision runs on Apple Silicon Neural Engine (~0.16-0.30s/page) using its own
        # vision_limit so ANE work is never blocked behind CPU RapidOCR fallback pages.
        if engine in {"auto", "apple_vision"}:
            vision = await self._vision_command()
            if vision:
                try:
                    async def recognize(source):
                        return json.loads(await command(str(vision), str(source), '--json', timeout=self.s.timeout))
                    async with _timed_limit(self.vision_limit):
                        boxes = await recognize(path)
                    text = '\n'.join(b['text'] for b in boxes)
                    trust_vision = (engine == "apple_vision") or self._vision_boxes_confident(boxes, text)
                    if trust_vision:
                        from .ocr_tables import financial_text, shareholder_text
                        layout = await financial_text(path, boxes, recognize, skip_crops=True)
                        if layout:
                            return layout, "apple_vision_table_v2"
                        share = shareholder_text(path, boxes)
                        if share:
                            return share, "apple_vision_shareholders_v2"
                        if self.s.rapid_table_enabled:
                            from .rapid_ocr import TABLE_HINT_RE, recover_table_text
                            # Only invoke SLANETPLUS RapidTable on genuine multi-column table layouts,
                            # not single-column charter/contract paragraphs merely mentioning "认缴出资".
                            has_multi_col = len(boxes) >= 16 and len({round(float(b.get("x", 0.0)), 1) for b in boxes}) >= 3
                            if has_multi_col and TABLE_HINT_RE.search(text[:600]):
                                try:
                                    async with _timed_limit(self.table_limit):
                                        table_layout = await asyncio.to_thread(
                                            recover_table_text,
                                            path,
                                            boxes,
                                            model_path=self.s.rapid_table_model_path,
                                            threads=self.s.rapidocr_threads,
                                        )
                                    if table_layout:
                                        return table_layout, "rapid_table_v1"
                                except Exception:
                                    pass
                        if usable_text(text):
                            return await self._rotate_ocr(path, (text.strip(), "apple_vision"))
                except (CapabilityError, TimeoutError):
                    pass
        rapid_ran = False
        if engine == "auto":
            async with _timed_limit(self.rapid_limit):
                rapid = await self._image_rapidocr(path)
            rapid_ran = True
            if rapid:
                return await self._rotate_ocr(path, rapid)
        rotated = await self._rotate_ocr(path)
        if rotated:
            return rotated
        async with _timed_limit(self.local_limit):
            text = await command(self.s.tesseract, str(path), "stdout", "-l", "chi_sim+eng", "--psm", "3", timeout=self.s.timeout)
            # Sparse/rotated forms are often blank under automatic segmentation.
            # Skip redundant multi-pass ROI retries when RapidOCR already confirmed a drawing/blank page.
            if not usable_text(text) and (not rapid_ran or not text.strip()):
                alternative=await command(self.s.tesseract,str(path),"stdout","-l","chi_sim+eng","--psm","6",timeout=self.s.timeout)
                if self._ocr_score(alternative)>self._ocr_score(text):text=alternative
            if not usable_text(text) and not rapid_ran:
                roi=await self._document_roi(path)
                if roi:
                    for psm in (6,11):
                        candidate=await command(self.s.tesseract,str(roi),"stdout","-l","chi_sim+eng","--psm",str(psm),timeout=self.s.timeout)
                        if self._ocr_score(candidate)>self._ocr_score(text):text=candidate
        if not text.strip():
            raise CapabilityError("local_ocr_empty")
        return text.strip(), "tesseract_roi" if path.with_name(path.stem+"-ocr-roi.png").exists() else "tesseract"

    def _read_pdf(self, path, engine):
        from .pdf_tables import extract_native_pdf_pages, pymupdf_available
        if pymupdf_available():
            try:
                texts, _flags = extract_native_pdf_pages(path, engine=engine, max_pages=self.s.max_pages)
                return Path(path), texts
            except CapabilityError:
                raise
            except Exception:
                # Fall back to pypdf if MuPDF fails on an unusual stream.
                pass
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            raise CapabilityError("encrypted_pdf_requires_review")
        if self.s.max_pages and len(reader.pages) > self.s.max_pages:
            raise CapabilityError("page_limit_exceeded")
        texts = []
        for page in reader.pages:
            try:
                text = (page.extract_text() or "") if engine not in {"mineru", "ocr"} else ""
                if text:
                    from .pdf_tables import bank_table_text
                    text = bank_table_text(page, text)
                texts.append(text)
            except Exception:
                texts.append("")  # A broken text layer can still be rendered/OCRed.
        return reader, texts

    @staticmethod
    def _subset_pdf(reader, pages):
        if isinstance(reader, Path):
            from .pdf_tables import pymupdf_available, subset_pdf_pymupdf
            if pymupdf_available():
                return subset_pdf_pymupdf(reader, pages)
            from pypdf import PdfReader
            reader = PdfReader(str(reader))
        from pypdf import PdfWriter
        writer = PdfWriter()
        for page in pages:
            writer.add_page(reader.pages[page - 1])
        stream = io.BytesIO()
        writer.write(stream)
        return stream.getvalue()

    async def render_page(self, path, page, prefix):
        from .pdf_tables import pymupdf_available, render_pdf_page_pymupdf
        if pymupdf_available() and self.s.pdftoppm == "pdftoppm" and command is _DEFAULT_COMMAND:
            await asyncio.to_thread(render_pdf_page_pymupdf, path, page, prefix.with_suffix(".png"), 160)
        elif shutil.which(self.s.pdftoppm):
            from .pdf_geometry import effective_dpi, page_dimensions
            width, height = await asyncio.to_thread(page_dimensions, path, page)
            dpi = effective_dpi(width, height)
            await command(self.s.pdftoppm, "-f", str(page), "-l", str(page), "-cropbox", "-r", str(dpi),
                          "-singlefile", "-png", str(path), str(prefix), timeout=self.s.timeout)
        elif pymupdf_available():
            await asyncio.to_thread(render_pdf_page_pymupdf, path, page, prefix.with_suffix(".png"), 160)
        elif importlib.util.find_spec("pypdfium2") is not None:
            # PDFium is not thread-safe: isolate native rendering per process.
            await command(sys.executable, str(Path(__file__).with_name("pdf_render.py")),
                          str(path), str(page), str(prefix.with_suffix(".png")), timeout=self.s.timeout)
        else:
            raise CapabilityError("pdf_renderer_missing")

    async def _parse_pdf(self, path, work, doc, engine):
        started = time.monotonic()
        # Native PDFs must never queue behind network OCR or MinerU.
        async with _timed_limit(self.native_limit):
            doc.timings["native_queue_seconds"] = round(time.monotonic() - started, 3)
            tick = time.monotonic()
            reader, texts = await asyncio.to_thread(self._read_pdf, path, engine)
            doc.timings["native_seconds"] = round(time.monotonic() - tick, 3)
        doc.expected_pages = len(texts)
        blocks = {i: Block(f"page-{i}", text, "native_pdf", page=i)
                  for i, text in enumerate(texts, 1) if usable_text(text)}
        missing = [i for i in range(1, len(texts) + 1) if i not in blocks]
        use_mineru = missing and (engine == "mineru" or (engine == "auto" and self.s.mineru_enabled))
        if use_mineru and path.stat().st_size > self.s.mineru_max_bytes:
            doc.warnings.append("文件较大，跳过整份MinerU上传，改用逐页OCR")
            use_mineru = False
        if use_mineru:
            tick = time.monotonic()
            # One request per document, preserving an explicit original-page map
            # for mixed PDFs. No extra parse of pages with a usable text layer.
            payload = path.read_bytes() if len(missing) == len(texts) else await asyncio.to_thread(self._subset_pdf, reader, missing)
            try:
                markdown, items = await self.clients.mineru(payload, path.name)
                grouped = {}
                invalid_location = False
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    text = mineru_item_text(item)
                    if not text:
                        continue
                    index = item.get("page_idx")
                    if type(index) is not int or not 0 <= index < len(missing):
                        invalid_location = True
                        continue
                    grouped.setdefault(missing[index], []).append(text)
                if invalid_location:
                    doc.warnings.append("MinerU存在无法定位的正文，逐页OCR核验；不猜测页码")
                else:
                    for page, parts in grouped.items():
                        blocks[page] = Block(f"page-{page}", "\n".join(parts), "mineru_page", page=page)
                if engine == "mineru" and (not grouped or invalid_location):
                    doc.blocks.append(Block("markdown", markdown, "mineru", locator="md_content"))
            except CapabilityError as exc:
                doc.warnings.append(f"MinerU {exc}; fallback OCR" if engine == "auto" else f"MinerU {exc}")
            doc.timings["mineru_seconds"] = round(time.monotonic() - tick, 3)
        missing = [i for i in range(1, len(texts) + 1) if i not in blocks]
        if missing and engine in {"auto", "ocr", "mineru"}:
            tick = time.monotonic()
            from .extraction import rolling_results
            async def ocr_page(page):
                try:
                    prefix = work / f"page-{page}"
                    async with _timed_limit(self.render_limit):
                        await self.render_page(path, page, prefix)
                    rendered_png = prefix.with_suffix(".png")
                    if rendered_png.exists():
                        doc.assets.append({"path": str(rendered_png), "locator": f"page:{page}", "page": page})
                    text, method = await self.image(rendered_png)
                    if not text.strip():
                        raise CapabilityError("empty_page")
                    return Block(f"page-{page}", text, method, page=page)
                except (CapabilityError, TimeoutError):
                    doc.warnings.append(f"page {page}: parsing failed; review required")
                    return None
            width = max(8, self.s.ocr_concurrency * 2, self.s.rapidocr_concurrency * 2)
            for block in await rolling_results([(page,) for page in missing], ocr_page, width):
                if isinstance(block, Block):
                    blocks[block.page] = block
            doc.timings["ocr_seconds"] = round(time.monotonic() - tick, 3)
        doc.blocks.extend(blocks[page] for page in sorted(blocks))
        doc.processed_pages = sorted(blocks)
        doc.failed_pages = [i for i in range(1, len(texts) + 1) if i not in blocks]
        if doc.failed_pages:
            doc.warnings.append("存在未完成解析的页，禁止将部分内容当成完整材料")

    @_record_parse_wait
    async def parse(self, path: Path, *, engine: str = "auto") -> ParsedDocument:
        if engine not in {"auto", "native", "ocr", "mineru"}:
            raise ValueError("unknown engine")
        if self.s.max_bytes and path.stat().st_size > self.s.max_bytes:
            raise CapabilityError("file_too_large")
        def checksum():
            digest = hashlib.sha256()
            with path.open("rb") as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(chunk)
            return digest.hexdigest()
        digest = await asyncio.to_thread(checksum)
        doc = ParsedDocument(digest[:24], digest, path.name, self.s.profile)
        work = self.s.data_dir / "parse_runs" / digest
        work.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        suffix = path.suffix.lower()
        if suffix == ".pdf":
            with path.open("rb") as source:
                signature = source.read(5)
            if signature != b"%PDF-":
                raise CapabilityError("invalid_pdf_signature")
            await self._parse_pdf(path, work, doc, engine)
        elif suffix in {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"}:
            with path.open("rb") as source:
                signature = source.read(12)
            if not (signature.startswith(b"\x89PNG\r\n\x1a\n") or signature.startswith(b"\xff\xd8\xff") or
                    (signature.startswith(b"RIFF") and signature[8:12] == b"WEBP") or
                    signature.startswith((b'II\x2a\x00', b'MM\x00\x2a', b'BM'))):
                raise CapabilityError("invalid_image_signature")
            from PIL import Image, ImageSequence
            with Image.open(path) as source:
                doc.expected_pages = getattr(source, 'n_frames', 1)
                if self.s.max_pages and doc.expected_pages > self.s.max_pages:
                    raise CapabilityError('too_many_pages')
                for index, frame in enumerate(ImageSequence.Iterator(source), 1):
                    image_path = path
                    if suffix not in {'.png', '.jpg', '.jpeg'}:
                        image_path = work / f'image-{index}.png'
                        frame.convert('RGB').save(image_path, 'PNG')
                    doc.assets.append({'path':str(image_path),'locator':f'image:{index}', 'page':index})
                    try:
                        text, method = await self.image(image_path)
                        doc.blocks.append(Block(f'image-{index}', text, method, page=index))
                        doc.processed_pages.append(index)
                    except (CapabilityError, TimeoutError, OSError):
                        doc.failed_pages.append(index)
        elif suffix in {".doc", ".wps", ".rtf", ".odt", ".ppt", ".pptx"}:
            if not shutil.which(self.s.soffice):
                raise CapabilityError("office_converter_missing")
            target_format = "pdf" if suffix in {'.ppt', '.pptx'} else "docx"
            converted = work / f"{path.stem}.{target_format}"
            async with _timed_limit(self.office_limit):
                await command(self.s.soffice, f"-env:UserInstallation={(work / 'office-profile').as_uri()}",
                              "--headless", "--convert-to", target_format, "--outdir", str(work), str(path),
                              timeout=max(120, self.s.document_timeout, path.stat().st_size / (1024 * 1024) * 2))
            if not converted.exists():
                raise CapabilityError("office_conversion_failed")
            if target_format == "pdf":
                await self._parse_pdf(converted, work, doc, engine)
            else:
                self._parse_docx(converted, doc)
                await self._docx_images(converted, work, doc)
        elif suffix == ".docx":
            self._parse_docx(path, doc)
            await self._docx_images(path, work, doc)
        elif suffix in {".xlsx", ".xls"}:
            if suffix == ".xlsx":
                from openpyxl import load_workbook
                formulas = load_workbook(path, data_only=False, read_only=True)
                values = load_workbook(path, data_only=True, read_only=True)
                try:
                    for si, sheet in enumerate(values):
                        for row_index, (row, frow) in enumerate(zip(sheet.iter_rows(), formulas[sheet.title].iter_rows()), 1):
                            cells = []
                            for c, f in zip(row, frow):
                                if f.data_type == "f" and c.value is None:
                                    doc.warnings.append(f"formula missing cached value: sheet#{si+1}/{f.coordinate}")
                                if c.value is not None or f.data_type == "f":
                                    cells.append(f"{c.coordinate}={c.value if c.value is not None else '[unavailable]'}")
                            if cells:
                                doc.blocks.append(Block(f"s{si}r{row_index}", " | ".join(cells), "native_xlsx", locator=f"{sheet.title}!{row_index}"))
                finally:
                    formulas.close(); values.close()
            else:
                import xlrd
                workbook = xlrd.open_workbook(path)
                try:
                    for si, sheet in enumerate(workbook.sheets()):
                        for ri in range(sheet.nrows):
                            cells = []
                            for ci, cell in enumerate(sheet.row(ri)):
                                value = cell.value
                                if value == '':continue
                                if cell.ctype == xlrd.XL_CELL_DATE:
                                    value = xlrd.xldate_as_datetime(value,workbook.datemode).isoformat(sep=' ')
                                elif cell.ctype == xlrd.XL_CELL_NUMBER and value.is_integer():
                                    value = int(value)
                                cells.append(f"C{ci+1}={value}")
                            if cells:
                                doc.blocks.append(Block(f"s{si}r{ri}", " | ".join(cells), "native_xls", locator=f"{sheet.name}!row:{ri+1}"))
                finally:
                    workbook.release_resources()
                doc.warnings.append("XLS读取缓存值；本版不验证公式源表达式")
        elif suffix == ".csv":
            def rows():
                csv.field_size_limit(sys.maxsize)
                for encoding in ("utf-8-sig", "gb18030"):
                    try:
                        with path.open("r", encoding=encoding, newline="") as source:
                            parsed = []
                            for i, row in enumerate(csv.reader(source), 1):
                                value = " | ".join(row)
                                if any(cell.strip() for cell in row):
                                    parsed.append(Block(f"row-{i}", value, "native_csv", locator=f"row:{i}"))
                            return parsed
                    except UnicodeDecodeError:
                        continue
                raise CapabilityError("csv_encoding_unsupported")
            doc.blocks.extend(await asyncio.to_thread(rows))
        elif suffix in {".txt", ".md"}:
            with path.open("r", encoding="utf-8-sig") as source:
                number = 0
                while text := source.read(64 * 1024):
                    if text.strip():
                        number += 1
                        doc.blocks.append(Block("text" if number == 1 else f"text-{number}", text,
                                                "native_text", locator="text" if number == 1 else f"text:{number}"))
        else:
            raise CapabilityError("unsupported_extension")
        if not any(b.text.strip() for b in doc.blocks):
            doc.status = "image_only" if doc.assets and not doc.failed_pages and not doc.failed_units else "failed"
        elif doc.failed_pages or doc.failed_units or doc.warnings:
            doc.status = "partial"
        else:
            doc.status = "parsed"
        if suffix in {".pdf", ".ppt", ".pptx"} and engine != "mineru":
            doc.warnings.append("文本解析完成不等于表格列结构或业务取数准确；需后续抽取校验")
        doc.elapsed_ms = round((time.monotonic() - started) * 1000)
        target = work / f"parsed-{self.s.profile}-{engine}.json"
        temporary = target.with_suffix(f".{uuid.uuid4().hex}.tmp")
        temporary.write_text(json.dumps(doc.to_dict(), ensure_ascii=False, indent=2))
        temporary.replace(target)
        return doc

    @staticmethod
    def _parse_docx(path: Path, doc: ParsedDocument):
        from docx import Document
        source = Document(path)
        # Preserve document order: table headers must not migrate ahead of all tables.
        from docx.text.paragraph import Paragraph
        from docx.table import Table
        from docx.oxml.ns import qn
        pi=0;ti=0
        for element in source.element.body:
            if element.tag == qn("w:p"):
                para=Paragraph(element,source);pi+=1
                if para.text.strip():
                    doc.blocks.append(Block(f"p{pi}",para.text,"native_docx",locator=f"paragraph:{pi}"))
            elif element.tag == qn("w:tbl"):
                table=Table(element,source);ti+=1
                for ri,row in enumerate(table.rows,1):
                    doc.blocks.append(Block(f"t{ti}r{ri}"," | ".join(c.text for c in row.cells),"native_docx",locator=f"table:{ti}/row:{ri}"))

    async def _docx_images(self, path: Path, work: Path, doc: ParsedDocument):
        """Read embedded images without mistaking native-text success for full coverage."""
        from zipfile import ZipFile
        from PIL import Image
        from lxml import etree
        seen=set()
        with ZipFile(path) as package:
            for name in package.namelist():
                if name.startswith('word/media/') and not name.endswith('/'):
                    raw=package.read(name);digest=hashlib.sha256(raw).hexdigest()
                    if digest in seen:continue
                    seen.add(digest);target=work/f'embedded-{digest[:20]}.png'
                    try:
                        with Image.open(io.BytesIO(raw)) as im: im.convert('RGB').save(target,'PNG')
                        doc.assets.append({'path':str(target),'locator':name})
                        text,method=await self.image(target)
                        if text.strip():doc.blocks.append(Block(f'embedded-{len(seen)}',text,method,locator=name))
                        else:doc.warnings.append(f'{name}：图片未识别到文字，原图保留供现场影像核对')
                    except (CapabilityError,TimeoutError,OSError,ValueError):
                        doc.failed_units.append({'locator':name,'reason':'embedded_image_ocr_failed'})
                elif re.fullmatch(r'word/(?:header|footer)\d+\.xml',name):
                    root=etree.fromstring(package.read(name),etree.XMLParser(resolve_entities=False,no_network=True))
                    text='\n'.join(''.join(p.itertext()) for p in root.findall('.//{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p'))
                    if text.strip():doc.blocks.append(Block(name,text,'native_docx',locator=name))
        # Text boxes live outside python-docx paragraph.text; keep their XML location.
        with ZipFile(path) as package:
            root=etree.fromstring(package.read('word/document.xml'),etree.XMLParser(resolve_entities=False,no_network=True))
            for index,box in enumerate(root.findall('.//{http://schemas.openxmlformats.org/wordprocessingml/2006/main}txbxContent'),1):
                text='\n'.join(''.join(p.itertext()) for p in box.findall('.//{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p'))
                if text.strip():doc.blocks.append(Block(f'textbox-{index}',text,'native_docx',locator=f'textbox:{index}'))

def capabilities(s: Settings) -> dict:
    from .pdf_tables import pdfplumber_available, pymupdf_available
    from .rapid_ocr import rapidocr_available, rapidtable_available
    return {
        "profile": s.profile,
        "local_ocr_installed": bool(shutil.which(s.tesseract) or rapidocr_available()),
        "local_ocr_engine": s.local_ocr_engine,
        "pymupdf_installed": pymupdf_available(),
        "pdfplumber_installed": pdfplumber_available(),
        "rapidocr_installed": rapidocr_available(),
        "rapidtable_installed": rapidtable_available(),
        "pdf_renderer_installed": bool(shutil.which(s.pdftoppm) or pymupdf_available() or importlib.util.find_spec("pypdfium2")),
        "mineru_url": s.mineru_url,
        "mineru_functional": "not_probed",
        "model_id": s.model_id,
        "model_configured": bool((s.model_key and s.model_base_url) or (s.model_transport == "dify" and s.dify_workflow_url and s.dify_api_key)),
        "vision_enabled": s.vision_enabled,
        "model_functional": "not_probed",
    }
