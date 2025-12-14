import argparse
import http.cookiejar
import json
import os
import random
import re
import sys
import urllib.parse
import urllib.request
from typing import Iterable, Optional


_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/143.0.0.0 Safari/537.36"
)

# 网页版请求会带一个很长的 header：x-goog-batchexecute-bgr
# 没有它时，部分文本（尤其是敏感/歧义词）会走不同的返回分支，导致结果和网页 Advanced 模式不一致。
# 该值可能会失效；失效时脚本会自动回退到不带该 header 的调用（但结果可能不同）。
_ENV_BGR = os.environ.get("GT_BATCHEXECUTE_BGR", "").strip()
_DEFAULT_BATCHEXECUTE_BGR = (
    "" if _ENV_BGR.lower() in {"auto", "browser"} else (_ENV_BGR or "")
) or (
    '[";ztC40IjQAAZdCZkifQlfe8Da7NF-hpQmADQBEArZ1Kepj2vxG7dWd7YrUrz07ovZRCeO57NeDnUEhXn94OZgH1zN5hJGuPqLERQHPXLoHwAAAI5PAAAABnUBB2MAQbztXH4s_hDpKCjm1yrYpp_QUBgu92GgUCb1auVCXdVu0TxGZxEdD6ssmJUR2rttut2Ak6x8901pP3HVgeFFto5nhAMAsZFZz72KYQi8WLK50liMAc68tgPznImEjhCmcsJvHxv-74CvqY9NhIwRi2c-JGYzy1jENodc3-7Y27vjvdgFgZcMe9GaDcRBVY6nxMgY-kOCyNl4ktZas9Z2QOd1eiCv0IEKp35NlRlMAbo7buBakH_nGzGnER_PM6qlq80Z5N61Aj8FoWYEYq99fXu4uUNLHm19iruPutuT2gdYWi7MX4yXxR2mETD-UBX8T2GTnTSkj3EodoYv__rVIMnap54TT788d_cSVNQII_pX58_ITZ35PB_Mc2HZgJ37wOcSOxEA1LLwbx2GDV4hKFZ8iELT4KpfS23zcjL-_a7X5MFgAsjDx8DB0wSmVQWm9HP-vtuVJDqsCyr7Z_L1oUxio6owOtx9dPQmHJKsoZMcUMc8Nu5Rlnyc7Z2sWP4Ld01Kp4UFpor7e3TL9VZtVhXqqjkY5LfFWD5AH1DbxPanuS_klEeqm76RbEG_xB0AysQddLaTLJqGGeNZSTPc04yTNNbuhTu47vsuJAvG6jP4yNjUEek8YKEeUd7SN6cIbYz8_4R9RMCgFhAQt5obcfW6EBxdmSC7ENWLg6-VoXCaqZRYgj0R41lGjF7Zg5X_z-Oyx4tYIDAMVN70iC3a8ZKYighpFn4c_LFJPYgMltJIZL2IU1OVO_rnUT4e1bflDdQyJUwvsnMvgjdpIVSCZjixg9VvnexwqgxUAKEIUdf9KH7CswL9GDKBKeLltZCSMjwZJqmaIbylbQVwPApohsY0w5_Xbl3ZIp8f71Ks-Qsyxb5Q9jBOVqgIqt0X8EDjEEP7RklILuCCe6CHwJ5d1ZAWDA5St6pvfl-xsxaBz2mVhIH9Y8JLHxO3PuAQN3fZzXnoCGj60xdjGYDlogwcX1NMR7gpqjMDhj5pCDHQfpT-6noazb8-x5N8DrnZe3tsPD-dFvoFYAiKNz2z-84nTshSf02z6xm9pS8VRcPJ-tKIQYM6GkBquVqXd9yU6EALCKCUQrKZ4_DLUsdvFCYios1dDMC5",null,null,623,null,null,null,0,"2"]'
)


class GoogleTranslateWebError(RuntimeError):
    pass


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


def _new_opener() -> urllib.request.OpenerDirector:
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def _get_session_params(opener: urllib.request.OpenerDirector, hl: str = "en-US") -> tuple[str, str, str]:
    page_url = "https://translate.google.com/?op=translate"
    req = urllib.request.Request(page_url, headers={"User-Agent": _UA, "Accept-Language": hl})
    html = opener.open(req, timeout=30).read().decode("utf-8", "replace")

    # Chrome 抓包里对应的查询参数：
    # f.sid = window.WIZ_global_data.FdrFJe
    # bl    = window.WIZ_global_data.cfb2h
    #
    # 不直接 json.loads 全量 WIZ_global_data（偶发会被截断/干扰），仅用正则提取关键字段更稳。
    f_sid_m = re.search(r'"FdrFJe"\s*:\s*"(-?\d+)"', html)
    bl_m = re.search(r'"cfb2h"\s*:\s*"([^"]+)"', html)
    if not f_sid_m or not bl_m:
        raise GoogleTranslateWebError("未提取到 f.sid(FdrFJe) 或 bl(cfb2h)，页面结构可能已变更")
    return f_sid_m.group(1), bl_m.group(1), hl


def _build_f_req(rpcid: str, payload: object) -> str:
    # 形如: [[["MkEWBc","<payload-json-string>",null,"generic"]]]
    payload_str = json.dumps(payload, separators=(",", ":"))
    return json.dumps([[[rpcid, payload_str, None, "generic"]]], separators=(",", ":"))


def _iter_json_lines(resp_text: str) -> Iterable[object]:
    # batchexecute 响应格式通常是：
    # )]}'
    #
    # <len>
    # <json>
    # <len>
    # <json>
    for line in resp_text.splitlines():
        if not line.startswith("[["):
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            continue


def _raw_json_decode(s: str) -> object:
    # 个别情况下末尾会带多余的 ']'，用 raw_decode 更稳
    dec = json.JSONDecoder()
    obj, _ = dec.raw_decode(s)
    return obj


def _extract_translation_from_mkewbc(inner: str) -> str:
    data = _raw_json_decode(inner)

    # 经验路径（与抓包结果一致）：data[1][0][0][5] 是分段翻译数组
    try:
        segments = data[1][0][0][5]
        parts: list[str] = []
        for seg in segments:
            if isinstance(seg, list) and seg and isinstance(seg[0], str):
                parts.append(seg[0])
        if parts:
            return "".join(parts)
    except Exception:
        pass

    raise GoogleTranslateWebError("未能从 MkEWBc 响应中提取翻译结果（路径可能已变更）")


def _extract_inner_from_batchexecute(resp_text: str, rpcid: str) -> str:
    inner: Optional[str] = None
    for obj in _iter_json_lines(resp_text):
        if not isinstance(obj, list):
            continue
        for item in obj:
            if (
                isinstance(item, list)
                and len(item) >= 3
                and item[0] == "wrb.fr"
                and item[1] == rpcid
                and isinstance(item[2], str)
            ):
                inner = item[2]
                break
        if inner is not None:
            break

    if inner is None:
        raise GoogleTranslateWebError(f"未在 batchexecute 响应中找到 {rpcid} 数据")
    return inner


def translate(
    text: str,
    sl: str = "auto",
    tl: str = "zh-CN",
    hl: str = "en-US",
    *,
    model: str = "advanced",
    bgr: Optional[str] = None,
) -> str:
    """
    通过 translate.google.com 网页版的 batchexecute(MkEWBc) 非官方接口进行翻译。

    注意：该接口是网页内部实现细节，可能随时变化或被限制；使用前请自行确认合规性/服务条款。
    """
    model_norm = model.strip().lower()
    if model_norm in {"advanced", "adv", "a"}:
        model_id = 1
    elif model_norm in {"classic", "cls", "c"}:
        model_id = 2
    else:
        raise GoogleTranslateWebError("model 仅支持 advanced 或 classic")

    opener = _new_opener()
    f_sid, bl, hl = _get_session_params(opener, hl=hl)

    rpcid = "MkEWBc"
    payload = [[text, sl, tl, 1, None, model_id], []]
    f_req = _build_f_req(rpcid, payload)
    body = urllib.parse.urlencode({"f.req": f_req}).encode("utf-8")

    reqid = random.randrange(100000, 999999)
    params = {
        "rpcids": rpcid,
        "source-path": "/",
        "f.sid": f_sid,
        "bl": bl,
        "hl": hl,
        "soc-app": "1",
        "soc-platform": "1",
        "soc-device": "1",
        "_reqid": str(reqid),
        "rt": "c",
    }
    url = "https://translate.google.com/_/TranslateWebserverUi/data/batchexecute?" + urllib.parse.urlencode(
        params
    )

    headers = {
        "User-Agent": _UA,
        "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
        "Origin": "https://translate.google.com",
        "Referer": "https://translate.google.com/",
        "X-Same-Domain": "1",
        "Accept-Language": hl,
    }

    # 使用网页里的 x-goog-batchexecute-bgr 可更贴近网页 Advanced 的输出
    # （例如：拼音、以及某些敏感词更“字面”的翻译）
    bgr_value = (_DEFAULT_BATCHEXECUTE_BGR if bgr is None else bgr).strip()
    if bgr_value:
        headers["X-Goog-Batchexecute-Bgr"] = bgr_value

    def _do_request(with_bgr: bool) -> str:
        req_headers = dict(headers)
        if not with_bgr:
            req_headers.pop("X-Goog-Batchexecute-Bgr", None)
        req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
        return opener.open(req, timeout=30).read().decode("utf-8", "replace")

    try:
        resp_text = _do_request(with_bgr=True)
    except Exception:
        resp_text = _do_request(with_bgr=False)

    inner = _extract_inner_from_batchexecute(resp_text, rpcid)
    return _extract_translation_from_mkewbc(inner)


def translate_browser(
    text: str,
    sl: str = "auto",
    tl: str = "zh-CN",
    hl: str = "en-US",
    *,
    model: str = "advanced",
    headless: bool = False,
    channel: Optional[str] = None,
    user_data_dir: Optional[str] = None,
    profile_directory: Optional[str] = None,
    cdp_url: Optional[str] = None,
    timeout_ms: int = 60000,
) -> tuple[str, Optional[str]]:
    """
    使用 Playwright 驱动浏览器，让网页自己发起 MkEWBc 请求，然后从响应里解析翻译。

    说明：
    - 要“和网页看到的一样”，优先使用有界面模式（默认）。
    - 可用 --cdp-url 复用你正在使用的 Chrome/Edge 会话；未提供时会自动启动一个带界面的 Chromium 并通过 CDP 连接。
    """
    model_norm = model.strip().lower()
    if model_norm not in {"advanced", "adv", "a"}:
        raise GoogleTranslateWebError("browser 引擎目前仅支持 advanced（网页 Advanced）")

    # Playwright 内部会启动 Node driver；部分 Node 版本会输出 deprecation warning，
    # 这里默认静默，避免污染命令行输出。
    os.environ.setdefault("NODE_NO_WARNINGS", "1")

    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except Exception as e:  # pragma: no cover
        raise GoogleTranslateWebError(
            "未安装 playwright：请先 pip install playwright，并执行 playwright install chromium"
        ) from e

    def _match_mkewbc_response(resp) -> bool:
        if resp.request.method != "POST":
            return False
        if "rpcids=MkEWBc" not in resp.url:
            return False
        post_data = resp.request.post_data or ""

        # 这里不能简单用 `text in decoded`：
        # - 多行文本会在 f.req 的 JSON 里以 \\n 形式出现，直接子串匹配会失败
        # - 复用 profile（--user-data-dir / --cdp-url）时，页面可能在加载阶段先自动请求一次历史文本
        # 因此应解析 f.req 并精确比对 payload 中的原文。
        try:
            qs = urllib.parse.parse_qs(post_data, keep_blank_values=True)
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
                        and payload[0][0] == text
                    ):
                        return True
            return False
        except Exception:
            return False

    url = "https://translate.google.com/?" + urllib.parse.urlencode(
        {"sl": sl, "tl": tl, "op": "translate"}
    )

    out: Optional[str] = None
    used_bgr: Optional[str] = None

    spawned_proc = None
    spawned_tmp_dir = None
    try:
        with sync_playwright() as p:
            effective_cdp_url = (cdp_url or "").strip() or None

            # 默认（且 headless=False 时）：启动一个“更像正常用户”的浏览器进程，再用 CDP 连接。
            # 经验上这比 Playwright 的 launch 更容易拿到与网页一致的输出分支。
            if not effective_cdp_url and not user_data_dir and not headless:
                import socket
                import subprocess
                import tempfile
                import time

                def _pick_free_port() -> int:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    try:
                        sock.bind(("127.0.0.1", 0))
                        return int(sock.getsockname()[1])
                    finally:
                        sock.close()

                def _resolve_exe() -> str:
                    ch = (channel or "").strip().lower()
                    if os.name == "nt" and ch in {"chrome", "msedge", "edge"}:
                        program_files = os.environ.get("PROGRAMFILES") or r"C:\Program Files"
                        program_files_x86 = os.environ.get("PROGRAMFILES(X86)") or r"C:\Program Files (x86)"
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
                    return p.chromium.executable_path

                exe = _resolve_exe()
                port = _pick_free_port()
                spawned_tmp_dir = tempfile.mkdtemp(prefix="gt-cdp-")
                spawned_proc = subprocess.Popen(
                    [
                        exe,
                        f"--remote-debugging-port={port}",
                        f"--user-data-dir={spawned_tmp_dir}",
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
                browser = p.chromium.connect_over_cdp(effective_cdp_url)
                close_browser = browser
                if browser.contexts:
                    context = browser.contexts[0]
                else:
                    context = browser.new_context(
                        locale=hl,
                        extra_http_headers={"Accept-Language": hl},
                    )
                    close_context = context
            elif user_data_dir:
                launch_args: list[str] = []
                if profile_directory:
                    launch_args.append(f"--profile-directory={profile_directory}")
                context = p.chromium.launch_persistent_context(
                    user_data_dir,
                    headless=headless,
                    channel=channel,
                    locale=hl,
                    extra_http_headers={"Accept-Language": hl},
                    args=launch_args,
                )
                close_context = context
            else:
                browser = p.chromium.launch(headless=headless, channel=channel)
                close_browser = browser
                context = browser.new_context(
                    locale=hl,
                    extra_http_headers={"Accept-Language": hl},
                )

            if context is None:
                raise GoogleTranslateWebError("browser 引擎未创建 context（Playwright 初始化失败）")

            page = context.new_page()
            resp_text: Optional[str] = None
            try:
                page.goto(url, timeout=timeout_ms, wait_until="load")
                page.wait_for_selector("textarea", timeout=timeout_ms)
                with page.expect_response(_match_mkewbc_response, timeout=timeout_ms) as resp_info:
                    page.fill("textarea", text)
                resp = resp_info.value
                used_bgr = (resp.request.headers or {}).get("x-goog-batchexecute-bgr")
                resp_text = resp.text()
            except PlaywrightTimeoutError as e:
                raise GoogleTranslateWebError("browser 引擎等待 MkEWBc 响应超时（网页结构/网络可能变化）") from e
            finally:
                try:
                    page.close()
                except Exception:
                    pass
                try:
                    if close_context is not None:
                        close_context.close()
                finally:
                    if close_browser is not None:
                        close_browser.close()

            if resp_text is None:
                raise GoogleTranslateWebError("browser 引擎未获取到响应文本")
            inner = _extract_inner_from_batchexecute(resp_text, "MkEWBc")
            out = _extract_translation_from_mkewbc(inner)
    finally:
        if spawned_proc is not None:
            try:
                spawned_proc.terminate()
            except Exception:
                pass
            try:
                spawned_proc.wait(timeout=5)
            except Exception:
                try:
                    spawned_proc.kill()
                except Exception:
                    pass
                try:
                    spawned_proc.wait(timeout=2)
                except Exception:
                    pass

            # Windows 下 Chrome 可能会残留子进程，这里尽量清理进程树
            if os.name == "nt" and spawned_proc.poll() is None:
                try:
                    import subprocess as _sp

                    _sp.run(
                        ["taskkill", "/PID", str(spawned_proc.pid), "/T", "/F"],
                        stdout=_sp.DEVNULL,
                        stderr=_sp.DEVNULL,
                        check=False,
                    )
                except Exception:
                    pass
        if spawned_tmp_dir is not None:
            try:
                import shutil

                shutil.rmtree(spawned_tmp_dir, ignore_errors=True)
            except Exception:
                pass

    if out is None:
        raise GoogleTranslateWebError("browser 引擎未得到翻译结果")
    return out, used_bgr


def _read_text_arg(text_arg: str) -> str:
    if text_arg != "-":
        return text_arg
    return sys.stdin.read()

def _prompt_with_default(prompt: str, default: str) -> str:
    value = input(f"{prompt}（默认 {default}）：").strip()
    return value or default


def _prompt_multiline_text() -> str:
    print("请输入要翻译的原文（可多行，输入空行结束）：")
    lines: list[str] = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if line == "":
            break
        lines.append(line)
    return "\n".join(lines).strip()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="调用 translate.google.com 网页 batchexecute(MkEWBc) 进行翻译")
    parser.add_argument("text", nargs="?", default=None, help="要翻译的文本；传 '-' 则从 stdin 读取；不传则交互输入")
    parser.add_argument("--sl", default="en", help="源语言，如 en / zh-CN / auto")
    parser.add_argument("--tl", default="zh-CN", help="目标语言，如 zh-CN / en / fr")
    parser.add_argument("--model", default="advanced", help="翻译模型：advanced（网页 Advanced）或 classic（网页 Classic）")
    parser.add_argument(
        "--bgr",
        default=None,
        help="手动指定 x-goog-batchexecute-bgr（也可用环境变量 GT_BATCHEXECUTE_BGR；传 auto/browser 则改用 browser 引擎）",
    )
    parser.add_argument("--hl", default="en-US", help="界面语言（影响部分返回/可用性），如 en-US")
    parser.add_argument(
        "--engine",
        default="browser",
        choices=["urllib", "browser"],
        help="翻译引擎：browser（默认，Playwright 驱动浏览器抓取网页请求）或 urllib（直接请求 batchexecute）",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="browser 引擎使用无界面模式（可能与网页不一致；默认有界面）",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="（兼容旧参数）等价于不传 --headless",
    )
    parser.add_argument(
        "--browser-channel",
        default=None,
        help="browser 引擎选择 channel（如 chrome/msedge）；默认使用 Playwright 自带 chromium",
    )
    parser.add_argument(
        "--user-data-dir",
        default=None,
        help="browser 引擎使用持久化用户目录（可复用 cookies/实验分流，更接近你日常浏览器的结果）；传 auto 会自动猜测常见路径；例如 Chrome 的 User Data 路径",
    )
    parser.add_argument(
        "--profile-directory",
        default=None,
        help="browser 引擎指定 Chrome Profile 目录名（如 Default / Profile 1）；仅在 --user-data-dir 生效",
    )
    parser.add_argument(
        "--print-bgr",
        action="store_true",
        help="输出 browser 引擎捕获到的 x-goog-batchexecute-bgr 到 stderr（调试用）",
    )
    parser.add_argument(
        "--cdp-url",
        default=None,
        help="browser 引擎连接到已启动的 Chrome/Chromium 的 CDP 地址（例如 http://127.0.0.1:9222），用于复用你正在使用的浏览器会话/分流",
    )
    args = parser.parse_args(argv)

    if args.text is None:
        text = _prompt_multiline_text()
        sl = _prompt_with_default("请输入源语言", args.sl)
        tl = _prompt_with_default("请输入目标语言", args.tl)
        model = _prompt_with_default("请选择翻译模型（advanced/classic）", args.model)
    else:
        text = _read_text_arg(args.text).strip()
        sl = args.sl
        tl = args.tl
        model = args.model

    if not text:
        print("空文本", file=sys.stderr)
        return 2

    try:
        bgr_arg = (args.bgr or "").strip()
        engine = args.engine
        if bgr_arg.lower() in {"auto", "browser"}:
            engine = "browser"

        if engine == "browser":
            user_data_dir = (args.user_data_dir or "").strip() or None
            if user_data_dir and user_data_dir.lower() == "auto":
                guessed = _guess_user_data_dir(args.browser_channel)
                if not guessed:
                    raise GoogleTranslateWebError("无法自动定位浏览器 User Data 路径，请手动传 --user-data-dir")
                user_data_dir = guessed

            out, bgr_used = translate_browser(
                text,
                sl=sl,
                tl=tl,
                hl=args.hl,
                model=model,
                headless=(False if args.headed else bool(args.headless)),
                channel=args.browser_channel,
                user_data_dir=user_data_dir,
                profile_directory=args.profile_directory,
                cdp_url=(args.cdp_url or "").strip() or None,
            )
            if args.print_bgr and bgr_used:
                print(bgr_used, file=sys.stderr)
        else:
            out = translate(text, sl=sl, tl=tl, hl=args.hl, model=model, bgr=args.bgr)
    except GoogleTranslateWebError as e:
        print(f"调用失败: {e}", file=sys.stderr)
        return 1

    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
