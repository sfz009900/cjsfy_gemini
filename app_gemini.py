import atexit
import json
import os
import queue
import re
import threading
import time
import urllib.parse
from concurrent.futures import Future
from typing import Any, Optional, Tuple

from flask import Flask, jsonify, request
from flask_cors import CORS

from config import DEBUG as _DEBUG
from config import DEFAULT_SOURCE_LANG as _DEFAULT_SOURCE_LANG
from config import DEFAULT_TARGET_LANG as _DEFAULT_TARGET_LANG
from config import HOST as _DEFAULT_HOST
from config import PORT as _DEFAULT_PORT
from google_translate_batchexecute import GoogleTranslateWebError
from google_translate_batchexecute import _extract_inner_from_batchexecute
from google_translate_batchexecute import _extract_translation_from_mkewbc
from google_translate_batchexecute import translate as google_translate

app = Flask(__name__)
CORS(app)

HOST = os.environ.get("TRANSLATE_HOST", _DEFAULT_HOST)
PORT = int(os.environ.get("TRANSLATE_PORT", str(_DEFAULT_PORT)))
DEBUG = bool(int(os.environ.get("TRANSLATE_DEBUG", "1" if _DEBUG else "0")))

GT_MODEL = os.environ.get("GT_MODEL", "advanced")
GT_HL = os.environ.get("GT_HL", "en-US")
GT_ENGINE = os.environ.get("GT_ENGINE", "browser").strip().lower()  # browser / urllib（默认强制 browser）
GT_HEADLESS = os.environ.get("GT_HEADLESS", "0") == "1"
GT_BROWSER_CHANNEL = (os.environ.get("GT_BROWSER_CHANNEL") or "").strip() or None
GT_USER_DATA_DIR = (os.environ.get("GT_USER_DATA_DIR") or "").strip() or None
GT_PROFILE_DIRECTORY = (os.environ.get("GT_PROFILE_DIRECTORY") or "").strip() or None
GT_CDP_URL = (os.environ.get("GT_CDP_URL") or "").strip() or None
try:
    GT_BROWSER_POOL_SIZE = int(os.environ.get("GT_BROWSER_POOL_SIZE", "1"))
except Exception:
    GT_BROWSER_POOL_SIZE = 1
GT_BROWSER_POOL_SIZE = max(1, GT_BROWSER_POOL_SIZE)
try:
    GT_BROWSER_TIMEOUT_MS = int(os.environ.get("GT_BROWSER_TIMEOUT_MS", "60000"))
except Exception:
    GT_BROWSER_TIMEOUT_MS = 60000

GT_WARMUP = os.environ.get("GT_WARMUP", "1") != "0"
try:
    GT_WARMUP_TIMEOUT_MS = int(os.environ.get("GT_WARMUP_TIMEOUT_MS", str(GT_BROWSER_TIMEOUT_MS)))
except Exception:
    GT_WARMUP_TIMEOUT_MS = GT_BROWSER_TIMEOUT_MS
GT_WARMUP_TIMEOUT_MS = max(1000, GT_WARMUP_TIMEOUT_MS)
GT_WARMUP_SL = (os.environ.get("GT_WARMUP_SL") or "en").strip() or "en"
GT_WARMUP_TL = (os.environ.get("GT_WARMUP_TL") or "zh-CN").strip() or "zh-CN"

# 失败时是否返回非 200（默认：不严格，失败时回退原文）
STRICT_ERRORS = os.environ.get("TRANSLATE_STRICT_ERRORS", "0") == "1"


def _short_text(value: Any, *, limit: int = 160) -> str:
    try:
        text = value if isinstance(value, str) else ("" if value is None else str(value))
    except Exception:
        return "<unprintable>"
    text = text.replace("\r", "\\r").replace("\n", "\\n")
    return text if len(text) <= limit else (text[:limit] + "…")


def _dlog(message: str) -> None:
    if not DEBUG:
        return
    try:
        print(message, flush=True)
    except Exception:
        pass


if GT_CDP_URL or GT_USER_DATA_DIR:
    if GT_BROWSER_POOL_SIZE != 1:
        _dlog("[config][warn] 检测到 GT_CDP_URL/GT_USER_DATA_DIR 已设置；为避免 profile/CDP 冲突，强制 GT_BROWSER_POOL_SIZE=1")
    GT_BROWSER_POOL_SIZE = 1

_dlog(
    f"[config] GT_ENGINE={GT_ENGINE!r} GT_MODEL={GT_MODEL!r} GT_HL={GT_HL!r} "
    f"GT_HEADLESS={GT_HEADLESS!r} GT_BROWSER_CHANNEL={GT_BROWSER_CHANNEL!r} "
    f"GT_USER_DATA_DIR={'set' if GT_USER_DATA_DIR else None} GT_PROFILE_DIRECTORY={GT_PROFILE_DIRECTORY!r} "
    f"GT_CDP_URL={GT_CDP_URL!r} GT_BROWSER_POOL_SIZE={GT_BROWSER_POOL_SIZE!r} GT_BROWSER_TIMEOUT_MS={GT_BROWSER_TIMEOUT_MS!r} "
    f"GT_WARMUP={GT_WARMUP!r} GT_WARMUP_TIMEOUT_MS={GT_WARMUP_TIMEOUT_MS!r} GT_WARMUP_SL={GT_WARMUP_SL!r} GT_WARMUP_TL={GT_WARMUP_TL!r} "
    f"STRICT_ERRORS={STRICT_ERRORS!r}"
)
if GT_MODEL.strip().lower() == "classic":
    _dlog("[config][warn] 当前 GT_MODEL=classic；某些短语会更口语化，例如 'slow fuck' 可能翻成 '慢他妈的'。如需字面结果请改为 advanced。")

try:
    import regex as _re_ux  # 支持 \p{...} Unicode 属性
    _HAS_REGEX = True
except Exception:
    _re_ux = re
    _HAS_REGEX = False

# 预编译 Emoji 匹配模式（用于 placeholder_markers 兼容）
if _HAS_REGEX:
    _EMOJI_PATTERN = _re_ux.compile(
        r"(?:(?:\p{Emoji_Presentation}|\p{Extended_Pictographic})(?:\uFE0F|\u200D(?:\p{Emoji_Presentation}|\p{Extended_Pictographic}))*)",
        _re_ux.UNICODE,
    )
else:
    _EMOJI_CLASS = (
        "["
        "\U0001F1E6-\U0001F1FF"
        "\U0001F300-\U0001F5FF"
        "\U0001F600-\U0001F64F"
        "\U0001F680-\U0001F6FF"
        "\U0001F700-\U0001F77F"
        "\U0001F780-\U0001F7FF"
        "\U0001F800-\U0001F8FF"
        "\U0001F900-\U0001F9FF"
        "\U0001FA00-\U0001FA6F"
        "\U0001FA70-\U0001FAFF"
        "\u2600-\u26FF"
        "\u2700-\u27BF"
        "]"
    )
    _EMOJI_PATTERN = _re_ux.compile(
        f"(?:{_EMOJI_CLASS}(?:\uFE0F)?(?:\u200D{_EMOJI_CLASS})*)",
        _re_ux.UNICODE,
    )

_LANG_MAP = {
    # English names
    "english": "en",
    "chinese": "zh-CN",
    "simplified chinese": "zh-CN",
    "traditional chinese": "zh-TW",
    "japanese": "ja",
    "korean": "ko",
    "french": "fr",
    "german": "de",
    "spanish": "es",
    "russian": "ru",
    "portuguese": "pt",
    "italian": "it",
    "arabic": "ar",
    "hindi": "hi",
    "indonesian": "id",
    "vietnamese": "vi",
    "thai": "th",
    "turkish": "tr",
    "ukrainian": "uk",
    "polish": "pl",
    "dutch": "nl",
    "swedish": "sv",
    "norwegian": "no",
    "danish": "da",
    "finnish": "fi",
    "czech": "cs",
    "greek": "el",
    "hebrew": "he",
    "persian": "fa",
    "bengali": "bn",
    "urdu": "ur",
    "malay": "ms",
    # Chinese names
    "英语": "en",
    "中文": "zh-CN",
    "汉语": "zh-CN",
    "简体中文": "zh-CN",
    "简中": "zh-CN",
    "繁体中文": "zh-TW",
    "繁中": "zh-TW",
    "日语": "ja",
    "韩语": "ko",
    "法语": "fr",
    "德语": "de",
    "西班牙语": "es",
    "俄语": "ru",
    "葡萄牙语": "pt",
    "意大利语": "it",
    "阿拉伯语": "ar",
    "印地语": "hi",
    "印尼语": "id",
    "越南语": "vi",
    "泰语": "th",
    "土耳其语": "tr",
    "乌克兰语": "uk",
    "波兰语": "pl",
    "荷兰语": "nl",
    "瑞典语": "sv",
    "挪威语": "no",
    "丹麦语": "da",
    "芬兰语": "fi",
    "捷克语": "cs",
    "希腊语": "el",
    "希伯来语": "he",
    "波斯语": "fa",
    "孟加拉语": "bn",
    "乌尔都语": "ur",
    "马来语": "ms",
}


def _canon_lang_code(code: Any) -> Optional[str]:
    if code is None:
        return None
    value = code if isinstance(code, str) else str(code)
    value = value.strip().replace("_", "-")
    if not value:
        return None

    mapped = _LANG_MAP.get(value) or _LANG_MAP.get(value.lower())
    if mapped:
        return mapped

    # 接受形如 en / zh-CN / pt-BR
    if not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z]{2,4})?", value):
        return None
    parts = value.split("-")
    parts[0] = parts[0].lower()
    if len(parts) > 1:
        parts[1] = parts[1].upper() if len(parts[1]) == 2 else parts[1].lower()
    return "-".join(parts)


def apply_placeholders(text: str, placeholder_markers: Any) -> Tuple[str, list[str]]:
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    if not placeholder_markers or not isinstance(placeholder_markers, list) or len(placeholder_markers) < 2:
        return text, []

    left_marker, right_marker = placeholder_markers[0], placeholder_markers[1]
    tag_marker = placeholder_markers[2] if len(placeholder_markers) > 2 else None
    if not left_marker or not right_marker:
        return text, []

    replacements: list[str] = []
    idx = 0

    def _subber(m):
        nonlocal idx
        content = m.group(0)
        replacements.append(content)
        if tag_marker:
            placeholder = f"<{tag_marker}{idx}></{tag_marker}{idx}>"
        else:
            placeholder = f"{left_marker}{idx}{right_marker}"
        idx += 1
        return placeholder

    try:
        placeholder_text = _EMOJI_PATTERN.sub(_subber, text)
    except Exception:
        return text, []

    return placeholder_text, replacements


def restore_placeholders(text: str, replacements: list[str], placeholder_markers: Any) -> str:
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    if not placeholder_markers or not isinstance(placeholder_markers, list) or len(placeholder_markers) < 2:
        return text
    if not replacements:
        return text

    left_marker, right_marker = placeholder_markers[0], placeholder_markers[1]
    tag_marker = placeholder_markers[2] if len(placeholder_markers) > 2 else None

    restored = text
    for i, content in enumerate(replacements):
        if tag_marker:
            placeholder = f"<{tag_marker}{i}></{tag_marker}{i}>"
        else:
            placeholder = f"{left_marker}{i}{right_marker}"
        restored = restored.replace(placeholder, content, 1)
    return restored


_GT_BROWSER_POOL = None
_GT_BROWSER_POOL_INIT_LOCK = threading.Lock()


def _is_advanced_model(model: str) -> bool:
    return (model or "").strip().lower() in {"advanced", "adv", "a"}


def _guess_user_data_dir(channel: Optional[str]) -> Optional[str]:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        return None

    ch = (channel or "").strip().lower()
    candidates: list[str] = []
    if not ch or ch == "chrome":
        candidates.append(os.path.join(local_app_data, "Google", "Chrome", "User Data"))
    if not ch or ch in {"msedge", "edge"}:
        candidates.append(os.path.join(local_app_data, "Microsoft", "Edge", "User Data"))

    for path in candidates:
        if os.path.isdir(path):
            return path
    return None


class _BrowserJob:
    def __init__(
        self,
        *,
        texts: list[str],
        sl: str,
        tl: str,
        hl: str,
        model: str,
        timeout_ms: int,
        future: Future,
    ) -> None:
        self.texts = texts
        self.sl = sl
        self.tl = tl
        self.hl = hl
        self.model = model
        self.timeout_ms = timeout_ms
        self.future = future


class _PlaywrightWorker(threading.Thread):
    def __init__(self, task_queue: "queue.Queue[Optional[_BrowserJob]]", *, worker_id: int) -> None:
        super().__init__(name=f"gt-playwright-{worker_id}", daemon=True)
        self._q = task_queue
        self._worker_id = worker_id
        self._ready_evt = threading.Event()

        self._pw = None
        self._browser = None
        self._close_browser = None
        self._context = None
        self._close_context = None
        self._page = None
        self._page_url = None
        self._spawned_proc = None
        self._spawned_tmp_dir = None

    @property
    def ready_event(self) -> threading.Event:
        return self._ready_evt

    def _ensure_context(self, *, hl: str, timeout_ms: int) -> None:
        if self._context is not None:
            return

        os.environ.setdefault("NODE_NO_WARNINGS", "1")
        try:
            from playwright.sync_api import sync_playwright
        except Exception as e:
            raise GoogleTranslateWebError(
                "未安装 playwright：请先 pip install playwright，并执行 playwright install chromium"
            ) from e

        pw = sync_playwright().start()
        self._pw = pw

        effective_cdp_url = (GT_CDP_URL or "").strip() or None

        # 参考 google_translate_batchexecute.translate_browser：headed 且未指定 cdp/user_data_dir 时，
        # 启动真实浏览器进程再通过 CDP 连接（更接近网页分流/输出）。
        if not effective_cdp_url and not GT_USER_DATA_DIR and not GT_HEADLESS:
            import socket
            import subprocess
            import tempfile
            import time
            import urllib.request

            def _pick_free_port() -> int:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    sock.bind(("127.0.0.1", 0))
                    return int(sock.getsockname()[1])
                finally:
                    sock.close()

            def _resolve_exe() -> str:
                ch = (GT_BROWSER_CHANNEL or "").strip().lower()
                if os.name == "nt" and ch in {"chrome", "msedge", "edge"}:
                    program_files = os.environ.get("PROGRAMFILES") or r"C:\\Program Files"
                    program_files_x86 = os.environ.get("PROGRAMFILES(X86)") or r"C:\\Program Files (x86)"
                    local_app_data = os.environ.get("LOCALAPPDATA") or ""
                    candidates: list[str] = []
                    if ch == "chrome":
                        candidates.extend(
                            [
                                os.path.join(program_files, "Google", "Chrome", "Application", "chrome.exe"),
                                os.path.join(program_files_x86, "Google", "Chrome", "Application", "chrome.exe"),
                                os.path.join(local_app_data, "Google", "Chrome", "Application", "chrome.exe"),
                            ]
                        )
                    else:
                        candidates.extend(
                            [
                                os.path.join(program_files, "Microsoft", "Edge", "Application", "msedge.exe"),
                                os.path.join(program_files_x86, "Microsoft", "Edge", "Application", "msedge.exe"),
                                os.path.join(local_app_data, "Microsoft", "Edge", "Application", "msedge.exe"),
                            ]
                        )
                    for exe in candidates:
                        if exe and os.path.isfile(exe):
                            return exe
                return pw.chromium.executable_path

            exe = _resolve_exe()
            port = _pick_free_port()
            self._spawned_tmp_dir = tempfile.mkdtemp(prefix="gt-cdp-")
            self._spawned_proc = subprocess.Popen(
                [
                    exe,
                    f"--remote-debugging-port={port}",
                    f"--user-data-dir={self._spawned_tmp_dir}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "about:blank",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            deadline = time.time() + max(5.0, timeout_ms / 1000.0)
            version_url = f"http://127.0.0.1:{port}/json/version"
            while True:
                try:
                    with urllib.request.urlopen(version_url, timeout=1) as f:
                        f.read(1)
                    break
                except Exception:
                    if time.time() >= deadline:
                        raise GoogleTranslateWebError("browser 引擎启动 CDP 超时（端口未就绪）")
                    time.sleep(0.2)

            effective_cdp_url = f"http://127.0.0.1:{port}"

        browser = None
        close_browser = None
        context = None
        close_context = None

        if effective_cdp_url:
            browser = pw.chromium.connect_over_cdp(effective_cdp_url)
            close_browser = browser
            if browser.contexts:
                context = browser.contexts[0]
            else:
                context = browser.new_context(locale=hl, extra_http_headers={"Accept-Language": hl})
                close_context = context
        else:
            user_data_dir = GT_USER_DATA_DIR
            if user_data_dir and user_data_dir.strip().lower() == "auto":
                user_data_dir = _guess_user_data_dir(GT_BROWSER_CHANNEL)
                if not user_data_dir:
                    _dlog("[translate][warn] GT_USER_DATA_DIR=auto 但未能自动定位浏览器 User Data，改用临时 profile")
                    user_data_dir = None

            if user_data_dir:
                launch_args: list[str] = []
                if GT_PROFILE_DIRECTORY:
                    launch_args.append(f"--profile-directory={GT_PROFILE_DIRECTORY}")
                context = pw.chromium.launch_persistent_context(
                    user_data_dir,
                    headless=GT_HEADLESS,
                    channel=GT_BROWSER_CHANNEL,
                    locale=hl,
                    extra_http_headers={"Accept-Language": hl},
                    args=launch_args,
                )
                close_context = context
            else:
                browser = pw.chromium.launch(headless=GT_HEADLESS, channel=GT_BROWSER_CHANNEL)
                close_browser = browser
                context = browser.new_context(locale=hl, extra_http_headers={"Accept-Language": hl})

        if context is None:
            raise GoogleTranslateWebError("browser 引擎未创建 context（Playwright 初始化失败）")

        self._browser = browser
        self._close_browser = close_browser
        self._context = context
        self._close_context = close_context

    def _ensure_page(self, *, url: str, timeout_ms: int) -> None:
        if self._context is None:
            raise GoogleTranslateWebError("browser 引擎未创建 context（Playwright 初始化失败）")

        if self._page is None:
            try:
                existing_pages = list(getattr(self._context, "pages", []))
            except Exception:
                existing_pages = []
            if existing_pages:
                # CDP 模式下通常会自带一个 about:blank 页面；复用它避免“多出一个空白标签页”
                self._page = existing_pages[0]
                for p in existing_pages[1:]:
                    try:
                        p.close()
                    except Exception:
                        pass
            else:
                self._page = self._context.new_page()
            self._page_url = None

        if self._page_url != url:
            self._page.goto(url, timeout=timeout_ms, wait_until="load")
            self._page.wait_for_selector("textarea", timeout=timeout_ms)
            self._page_url = url
            return

        # 同一个 url：尽量复用，若页面异常则重载一次
        try:
            self._page.wait_for_selector("textarea", timeout=min(2000, timeout_ms))
        except Exception:
            self._page.goto(url, timeout=timeout_ms, wait_until="load")
            self._page.wait_for_selector("textarea", timeout=timeout_ms)

    def _reset_page(self) -> None:
        if self._page is not None:
            try:
                self._page.close()
            except Exception:
                pass
        self._page = None
        self._page_url = None

    def _close_context_and_browser(self) -> None:
        self._reset_page()
        try:
            if self._close_context is not None:
                try:
                    self._close_context.close()
                except Exception:
                    pass
        finally:
            try:
                if self._close_browser is not None:
                    try:
                        self._close_browser.close()
                    except Exception:
                        pass
            finally:
                self._context = None
                self._close_context = None
                self._browser = None
                self._close_browser = None

    def _cleanup_spawned(self) -> None:
        if self._spawned_proc is not None:
            try:
                self._spawned_proc.terminate()
            except Exception:
                pass
            try:
                self._spawned_proc.wait(timeout=5)
            except Exception:
                try:
                    self._spawned_proc.kill()
                except Exception:
                    pass
                try:
                    self._spawned_proc.wait(timeout=2)
                except Exception:
                    pass
            if os.name == "nt" and self._spawned_proc.poll() is None:
                try:
                    import subprocess as _sp

                    _sp.run(
                        ["taskkill", "/PID", str(self._spawned_proc.pid), "/T", "/F"],
                        stdout=_sp.DEVNULL,
                        stderr=_sp.DEVNULL,
                        check=False,
                    )
                except Exception:
                    pass
        if self._spawned_tmp_dir is not None:
            try:
                import shutil

                shutil.rmtree(self._spawned_tmp_dir, ignore_errors=True)
            except Exception:
                pass
        self._spawned_proc = None
        self._spawned_tmp_dir = None

    def _shutdown(self) -> None:
        try:
            self._reset_page()
            self._close_context_and_browser()
        finally:
            try:
                if self._pw is not None:
                    try:
                        self._pw.stop()
                    except Exception:
                        pass
            finally:
                self._pw = None
                self._cleanup_spawned()

    def _match_mkewbc_response(self, resp, *, expected_text: str) -> bool:
        if resp.request.method != "POST":
            return False
        if "rpcids=MkEWBc" not in resp.url:
            return False
        post_data = resp.request.post_data or ""
        try:
            qs = urllib.parse.parse_qs(post_data)
            f_req = (qs.get("f.req") or [None])[0]
            if not f_req:
                return False
            outer = json.loads(f_req)
            for group in outer if isinstance(outer, list) else []:
                if not isinstance(group, list):
                    continue
                for call in group:
                    if not (isinstance(call, list) and len(call) >= 2):
                        continue
                    if call[0] != "MkEWBc":
                        continue
                    if not isinstance(call[1], str):
                        continue
                    payload = json.loads(call[1])
                    if (
                        isinstance(payload, list)
                        and payload
                        and isinstance(payload[0], list)
                        and payload[0]
                        and payload[0][0] == expected_text
                    ):
                        return True
            return False
        except Exception:
            return False

    def _translate_batch_once(
        self,
        *,
        texts: list[str],
        sl: str,
        tl: str,
        hl: str,
        model: str,
        timeout_ms: int,
    ) -> tuple[list[str], list[Optional[str]]]:
        if not _is_advanced_model(model):
            raise GoogleTranslateWebError("browser 引擎仅支持 advanced（网页 Advanced）")
        if self._context is None:
            raise GoogleTranslateWebError("browser 引擎未创建 context（Playwright 初始化失败）")

        url = "https://translate.google.com/?" + urllib.parse.urlencode({"sl": sl, "tl": tl, "op": "translate"})

        outs: list[str] = []
        errs: list[Optional[str]] = []
        self._ensure_page(url=url, timeout_ms=timeout_ms)
        page = self._page
        if page is None:
            raise GoogleTranslateWebError("browser 引擎未创建 page（Playwright 初始化失败）")

        for t in texts:
            try:
                page.fill("textarea", "")
                with page.expect_response(
                    lambda r, _t=t: self._match_mkewbc_response(r, expected_text=_t),
                    timeout=timeout_ms,
                ) as resp_info:
                    page.fill("textarea", t)
                resp_text = resp_info.value.text()
                inner = _extract_inner_from_batchexecute(resp_text, "MkEWBc")
                outs.append(_extract_translation_from_mkewbc(inner))
                errs.append(None)
            except Exception as e:
                outs.append(t)  # 失败回退原文（保持旧行为）
                errs.append(str(e))
                # 当前 tab 出问题：重建 tab 并回到同一 url，避免影响后续段落
                try:
                    self._reset_page()
                    self._ensure_page(url=url, timeout_ms=timeout_ms)
                    page = self._page
                    if page is None:
                        raise GoogleTranslateWebError("browser 引擎重建 page 失败")
                except Exception:
                    pass

        return outs, errs

    def run(self) -> None:
        # 预热：让浏览器/页面在服务启动时就准备好（便于“启动就弹出 N 个标签页”）
        if GT_WARMUP and (GT_ENGINE or "browser").strip().lower() != "urllib":
            try:
                warm_sl = _canon_lang_code(GT_WARMUP_SL) or GT_WARMUP_SL or "en"
                warm_tl = _canon_lang_code(GT_WARMUP_TL) or GT_WARMUP_TL or "zh-CN"
                warm_url = "https://translate.google.com/?" + urllib.parse.urlencode(
                    {"sl": warm_sl, "tl": warm_tl, "op": "translate"}
                )
                self._ensure_context(hl=GT_HL, timeout_ms=GT_WARMUP_TIMEOUT_MS)
                self._ensure_page(url=warm_url, timeout_ms=GT_WARMUP_TIMEOUT_MS)
            except Exception as e:
                _dlog(f"[translate][warmup] worker={self._worker_id} failed: {e}")
            finally:
                self._ready_evt.set()
        else:
            self._ready_evt.set()

        while True:
            job = self._q.get()
            if job is None:
                break

            fut = job.future
            try:
                self._ensure_context(hl=job.hl, timeout_ms=job.timeout_ms)
                try:
                    outs, errs = self._translate_batch_once(
                        texts=job.texts,
                        sl=job.sl,
                        tl=job.tl,
                        hl=job.hl,
                        model=job.model,
                        timeout_ms=job.timeout_ms,
                    )
                except Exception:
                    # 尝试重建一次 context 再重试
                    self._close_context_and_browser()
                    self._ensure_context(hl=job.hl, timeout_ms=job.timeout_ms)
                    outs, errs = self._translate_batch_once(
                        texts=job.texts,
                        sl=job.sl,
                        tl=job.tl,
                        hl=job.hl,
                        model=job.model,
                        timeout_ms=job.timeout_ms,
                    )
                fut.set_result((outs, errs))
            except Exception as e:
                try:
                    fut.set_exception(e)
                except Exception:
                    pass

        self._shutdown()


class _PlaywrightTranslatorPool:
    def __init__(self, *, size: int) -> None:
        self._q: "queue.Queue[Optional[_BrowserJob]]" = queue.Queue()
        self._workers = [_PlaywrightWorker(self._q, worker_id=i) for i in range(size)]
        for w in self._workers:
            w.start()

    def wait_ready(self, *, timeout_ms: int) -> bool:
        deadline = time.time() + max(0.0, timeout_ms / 1000.0)
        for w in self._workers:
            remaining = deadline - time.time()
            if remaining <= 0:
                return False
            if not w.ready_event.wait(timeout=remaining):
                return False
        return True

    def translate_batch(
        self,
        texts: list[str],
        *,
        sl: str,
        tl: str,
        hl: str,
        model: str,
        timeout_ms: int,
    ) -> tuple[list[str], list[Optional[str]]]:
        fut: Future = Future()
        self._q.put(
            _BrowserJob(texts=texts, sl=sl, tl=tl, hl=hl, model=model, timeout_ms=timeout_ms, future=fut)
        )
        return fut.result(timeout=(timeout_ms / 1000.0) + 10.0)

    def close(self) -> None:
        for _ in self._workers:
            self._q.put(None)
        for w in self._workers:
            try:
                w.join(timeout=5)
            except Exception:
                pass


def _get_browser_pool() -> _PlaywrightTranslatorPool:
    global _GT_BROWSER_POOL
    if _GT_BROWSER_POOL is not None:
        return _GT_BROWSER_POOL
    with _GT_BROWSER_POOL_INIT_LOCK:
        if _GT_BROWSER_POOL is None:
            _dlog(f"[translate] 初始化 Playwright pool：size={GT_BROWSER_POOL_SIZE} headless={GT_HEADLESS}")
            _GT_BROWSER_POOL = _PlaywrightTranslatorPool(size=GT_BROWSER_POOL_SIZE)
            atexit.register(_GT_BROWSER_POOL.close)
    return _GT_BROWSER_POOL


def _translate_texts(texts: list[str], *, sl: str, tl: str) -> tuple[list[str], list[Optional[str]]]:
    engine = (GT_ENGINE or "browser").strip().lower()
    if engine == "urllib":
        outs: list[str] = []
        errs: list[Optional[str]] = []
        for t in texts:
            try:
                outs.append(google_translate(t, sl=sl, tl=tl, hl=GT_HL, model=GT_MODEL))
                errs.append(None)
            except Exception as e:
                outs.append(t)
                errs.append(str(e))
        return outs, errs

    if not _is_advanced_model(GT_MODEL):
        raise GoogleTranslateWebError("browser 引擎仅支持 advanced（网页 Advanced）；请设置环境变量 GT_MODEL=advanced")

    pool = _get_browser_pool()
    return pool.translate_batch(texts, sl=sl, tl=tl, hl=GT_HL, model=GT_MODEL, timeout_ms=GT_BROWSER_TIMEOUT_MS)


@app.route("/", methods=["GET"])
def index():
    return jsonify(
        {
            "status": "running",
            "service": "Immersive Translate /translate -> Google Translate (batchexecute)",
            "endpoint": "/translate",
        }
    )


@app.route("/translate", methods=["POST"])
def translate_immersive():
    try:
        data = request.get_json(force=True, silent=True) or {}
        if not isinstance(data, dict):
            data = {}

        source_lang_in = data.get("source_lang", _DEFAULT_SOURCE_LANG)
        target_lang_in = data.get("target_lang", _DEFAULT_TARGET_LANG)
        text_list = data.get("text_list", [])
        placeholder_markers = data.get("placeholder_markers", None)

        # 沉浸式翻译常用：source_lang/target_lang 可能是 "English"/"Chinese" 也可能是 "en"/"zh-CN"
        sl = _canon_lang_code(source_lang_in) or _canon_lang_code(_DEFAULT_SOURCE_LANG) or "auto"
        tl = _canon_lang_code(target_lang_in) or _canon_lang_code(_DEFAULT_TARGET_LANG) or "en"

        if not isinstance(text_list, list):
            text_list = []

        _dlog(
            "[translate] "
            f"source_lang_in={source_lang_in!r} target_lang_in={target_lang_in!r} "
            f"sl={sl!r} tl={tl!r} model={GT_MODEL!r} hl={GT_HL!r} "
            f"text_list_len={len(text_list)} placeholder_markers={'yes' if placeholder_markers else 'no'}"
        )

        items: list[dict[str, Any]] = []
        to_translate: list[str] = []

        for idx, text in enumerate(text_list):
            raw_text = text if isinstance(text, str) else ("" if text is None else str(text))
            prefix_ws_m = re.match(r"^\s+", raw_text)
            suffix_ws_m = re.search(r"\s+$", raw_text)
            prefix_ws = prefix_ws_m.group(0) if prefix_ws_m else ""
            suffix_ws = suffix_ws_m.group(0) if suffix_ws_m else ""
            core_text = raw_text[len(prefix_ws) : (len(raw_text) - len(suffix_ws) if suffix_ws else len(raw_text))]

            _dlog(
                f"[translate] idx={idx} raw_text={_short_text(raw_text)!r} "
                f"core_text={_short_text(core_text)!r} "
                f"prefix_ws_len={len(prefix_ws)} suffix_ws_len={len(suffix_ws)} "
                f"sl={sl!r}"
            )

            if placeholder_markers:
                text_with_placeholders, replacements = apply_placeholders(core_text, placeholder_markers)
            else:
                text_with_placeholders, replacements = core_text, []

            item = {
                "idx": idx,
                "raw_text": raw_text,
                "prefix_ws": prefix_ws,
                "suffix_ws": suffix_ws,
                "text_in": text_with_placeholders,
                "replacements": replacements,
                "skip": (not text_with_placeholders.strip()),
            }
            items.append(item)
            if not item["skip"]:
                to_translate.append(text_with_placeholders)

        outs: list[str] = []
        errs: list[Optional[str]] = []
        try:
            if to_translate:
                outs, errs = _translate_texts(to_translate, sl=sl, tl=tl)
        except GoogleTranslateWebError as exc:
            if STRICT_ERRORS:
                return jsonify({"error": str(exc)}), 500
            _dlog(f"[translate][error] GoogleTranslateWebError: {exc}")
            outs = to_translate
            errs = [str(exc)] * len(to_translate)
        except Exception as exc:
            if STRICT_ERRORS:
                return jsonify({"error": str(exc)}), 500
            _dlog(f"[translate][error] Exception: {exc}")
            outs = to_translate
            errs = [str(exc)] * len(to_translate)

        if STRICT_ERRORS and any(errs):
            first_err = next((e for e in errs if e), "unknown error")
            return jsonify({"error": first_err}), 500

        translations = []
        out_pos = 0
        for item in items:
            idx = int(item["idx"])
            raw_text = str(item["raw_text"])
            prefix_ws = str(item["prefix_ws"])
            suffix_ws = str(item["suffix_ws"])
            text_in = str(item["text_in"])
            replacements = item.get("replacements") or []

            if item.get("skip"):
                translated_text = raw_text
                translations.append({"detected_source_lang": str(source_lang_in), "text": translated_text})
                _dlog(
                    f"[translate] idx={idx} skip(empty) out={_short_text(translated_text)!r} "
                    f"detected_source_lang={str(source_lang_in)!r}"
                )
                continue

            translated_text = outs[out_pos] if out_pos < len(outs) else text_in
            err = errs[out_pos] if out_pos < len(errs) else "missing result"
            out_pos += 1

            if err:
                _dlog(f"[translate][warn] idx={idx} failed: {err}")
                translated_text = raw_text
            else:
                if placeholder_markers and replacements and translated_text:
                    translated_text = restore_placeholders(translated_text, replacements, placeholder_markers)
                if (prefix_ws or suffix_ws) and translated_text is not None:
                    translated_text = f"{prefix_ws}{translated_text}{suffix_ws}"

            detected_out = str(source_lang_in)
            _dlog(
                f"[translate] idx={idx} out={_short_text(translated_text)!r} detected_source_lang={detected_out!r}"
            )
            translations.append({"detected_source_lang": detected_out, "text": translated_text})

        return jsonify({"translations": translations})

    except Exception as exc:
        data = request.get_json(force=True, silent=True) or {}
        text_list = data.get("text_list", []) if isinstance(data, dict) else []
        if not isinstance(text_list, list):
            text_list = []
        return (
            jsonify(
                {
                    "error": str(exc),
                    "translations": [
                        {"detected_source_lang": "auto", "text": (t if isinstance(t, str) else str(t))}
                        for t in text_list
                    ],
                }
            ),
            500,
        )


if __name__ == "__main__":
    print(f"Starting /translate relay on http://{HOST}:{PORT}")
    print("Route: POST /translate")
    if GT_WARMUP and (GT_ENGINE or "browser").strip().lower() != "urllib":
        try:
            pool = _get_browser_pool()
            ok = pool.wait_ready(timeout_ms=GT_WARMUP_TIMEOUT_MS)
            if not ok:
                _dlog("[translate][warmup] 等待浏览器预热超时，服务仍将继续启动")
        except Exception as e:
            _dlog(f"[translate][warmup] 初始化失败：{e}")
    app.run(host=HOST, port=PORT, debug=DEBUG, use_reloader=False, threaded=True)
