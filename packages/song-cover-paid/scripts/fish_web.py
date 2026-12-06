"""Submit and resume paid Fish website jobs through the English browser UI."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import tempfile
import time
from urllib.parse import parse_qs, urlsplit


TOOLS = {"split": "stem-splitter", "convert": "voice-changer"}
OUTPUTS = {"split": ("vocals", "backing"), "convert": ("converted",)}
MAX_MB = {"split": 32, "convert": 100}
PREFIXES = {"vocals": "isolated-", "backing": "residual-", "converted": "converted-"}
CREDITS = re.compile(r"([\d,]+)\s*/\s*([\d,]+|—)\s+credits\b", re.I)


def result(state, detail, checkpoint=None, **extra):
    data = {"state": state, "detail": detail, **extra}
    for field in ("task_url", "quote_credits"):
        if checkpoint and checkpoint.get(field) is not None:
            data[field] = checkpoint[field]
    return data


def persist(path, data):
    # The charge fence must survive a renderer crash, including before click's ACK.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
        temporary = f.name
    os.replace(temporary, path)
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextmanager
def locked(path):
    # A closed descriptor releases the lock even if Python is killed.
    with path.open("a+b") as f:
        if os.name == "nt":
            import msvcrt
            if f.tell() == 0:
                f.write(b"0")
                f.flush()
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def interactive_browser_args(profile, proc=Path("/proc")):
    """Linux Chromium holds this symlink until the last window for the profile exits."""
    try:
        host, pid = os.readlink(profile / "SingletonLock").rsplit("-", 1)
        if host != socket.gethostname() or not pid.isascii() or not pid.isdecimal():
            return ()
        argv = (proc / pid / "cmdline").read_bytes().split(b"\0")
        if (Path(os.fsdecode(argv[0])).name in {"chrome", "chromium", "chromium-browser", "google-chrome"}
                and os.fsencode("--user-data-dir=" + str(profile)) in argv
                and not any(arg.startswith(b"--headless") for arg in argv)):
            return argv
    except (OSError, ValueError):
        pass
    return ()


def dedicated_cdp(profile, argv):
    # Only the deliberately enabled, loopback-only browser for this exact profile.
    if not {b"--remote-debugging-address=127.0.0.1", b"--remote-debugging-port=0"}.issubset(argv):
        return None
    try:
        port, path = (profile / "DevToolsActivePort").read_text().splitlines()
        if port.isascii() and port.isdecimal() and 1 <= int(port) <= 65535 and re.fullmatch(
                r"/devtools/browser/[a-f0-9-]{36}", path, re.I):
            return f"ws://127.0.0.1:{port}{path}"
    except (OSError, ValueError):
        pass
    return None


def wait_for_browser(cp):
    return result("retryable", "专用配置正由无法连接的 Chromium 窗口占用，稍后重试。", cp)


def browser_failure(exc, cp):
    if cp.get("attempted") and not cp.get("task_url"):
        return result("uncertain", "提交结果待核对，请通过 Fish History 找回任务。", cp)
    transient = isinstance(exc, (TimeoutError, ConnectionError))
    if type(exc).__module__.startswith("playwright."):
        transient |= type(exc).__name__ in {"TimeoutError", "TargetClosedError"} or any(
            marker in str(exc) for marker in ("net::ERR_CONNECTION_", "net::ERR_TIMED_OUT",
                "net::ERR_NETWORK_CHANGED", "net::ERR_NAME_NOT_RESOLVED", "ECONNREFUSED",
                "ECONNRESET", "socket hang up", "Page crashed", "Target crashed",
                "Target page, context or browser has been closed"))
    if transient:
        return result("retryable", "连接 Fish 或等待网页控件超时。", cp)
    return result("waiting_input", "请检查专用 Chromium、Fish 网页控件或本地任务记录。", cp)


def inspect_attached_pages(browser, upload_name=None):
    guest = False
    if len(browser.contexts) != 1:
        return None, guest
    # Use the tab that proved membership. Session storage stays in this tab
    # across navigations. Other accounts, login dialogs and tabs stay untouched.
    for page in reversed(browser.contexts[0].pages):
        url = urlsplit(page.url)
        if url.scheme != "https" or url.netloc != "fish.audio" or not url.path.startswith("/app/"):
            continue
        try:
            # An open picker hides the banner from the accessibility tree. Only
            # recover a modal tab whose background form contains this exact upload.
            if upload_name and page.get_by_role("dialog", name="Select Voice", exact=True).is_visible():
                panel = page.locator('[role="tabpanel"]').get_by_text(upload_name + " (", exact=False)
                if panel.count() == 1 and any(re.search(r"\bMy Team\b", text)
                                              for text in page.locator("header").all_inner_texts()):
                    return page, guest
                continue
            header = page.get_by_role("banner")
            if not header.is_visible():
                continue
            if header.get_by_role("button", name="Login / Sign up").is_visible():
                guest = True
                continue
            if re.search(r"\b(?:My Team|Upgrade|Plus)\b", header.inner_text(timeout=1500), re.I):
                return page, guest
        except Exception:
            continue
    return None, guest


def attached_page(browser, upload_name=None):
    return inspect_attached_pages(browser, upload_name)[0]


def reload_crashed_fish_tab(browser):
    # Playwright's pages list omits renderers that already crashed before attachment.
    # Reload the original tab to retain its session storage. Never restore from a copied token.
    if len(browser.contexts) != 1:
        return False
    cdp = browser.new_browser_cdp_session()
    try:
        for tab in cdp.send("Target.getTargets")["targetInfos"]:
            url = urlsplit(tab.get("url", ""))
            if (tab.get("type") != "page" or url.scheme != "https" or url.netloc != "fish.audio"
                    or url.path.rstrip("/") not in {"/app/voice-changer", "/app/stem-splitter",
                                                    "/voice-changer", "/stem-splitter", "/stem-splitter/vocals"}):
                continue
            session = cdp.send("Target.attachToTarget", {"targetId": tab["targetId"], "flatten": False})["sessionId"]
            crashed = enabled = False

            def inspector_event(event):
                nonlocal crashed, enabled
                if event["sessionId"] == session:
                    message = json.loads(event["message"])
                    if message.get("method") == "Inspector.targetCrashed":
                        crashed = True
                    if message.get("id") == 1:
                        enabled = True

            cdp.on("Target.receivedMessageFromTarget", inspector_event)
            try:
                def send(identifier, method):
                    cdp.send("Target.sendMessageToTarget", {
                        "sessionId": session, "message": json.dumps({"id": identifier, "method": method})})

                send(1, "Inspector.enable")
                # Inspector replays targetCrashed before its enable acknowledgement.
                deadline = time.monotonic() + 1
                while not enabled and not crashed and time.monotonic() < deadline:
                    cdp.send("Target.getTargetInfo", {"targetId": tab["targetId"]})
                    if not enabled and not crashed:
                        time.sleep(.05)
                if crashed:
                    send(2, "Page.reload")
                    return True
            finally:
                cdp.remove_listener("Target.receivedMessageFromTarget", inspector_event)
                cdp.send("Target.detachFromTarget", {"sessionId": session})
        return False
    finally:
        cdp.detach()


def task_link(stage, url):
    """Accept only a result page on the same Fish tool; discard other query data."""
    if not isinstance(url, str):
        return None
    try:
        p = urlsplit(url)
        ids = parse_qs(p.query).get("taskId", [])
        allowed = {"/app/" + TOOLS[stage], "/" + TOOLS[stage]}
        if stage == "split":
            allowed.add("/stem-splitter/vocals")
        if (p.scheme == "https" and p.netloc == "fish.audio" and p.path.rstrip("/") in allowed
                and len(ids) == 1 and re.fullmatch(r"[0-9a-fA-F]{32}", ids[0])):
            return "https://fish.audio" + p.path.rstrip("/") + "/?taskId=" + ids[0]
    except ValueError:
        pass
    return None


def quote(panel):
    match = CREDITS.search(panel.inner_text(timeout=5000))
    if match is None or match[2] == "—":
        return None
    return tuple(int(n.replace(",", "")) for n in match.groups())


def configure(page, stage, source, upload_name, voice_id):
    panel = page.get_by_role("tabpanel", name="Separate" if stage == "split" else "Convert", exact=True)
    panel.wait_for(state="visible", timeout=20000)
    # Upload under a job-specific filename so a history result can be matched to this input.
    # The submitted bytes are the unmodified source file.
    import mimetypes
    media = {"name": upload_name, "mimeType": mimetypes.guess_type(source.name)[0] or "application/octet-stream",
             "buffer": source.read_bytes()}
    panel.locator("[data-audio-upload-card] input[type=file]").set_input_files(media)
    panel.get_by_text(upload_name + " (", exact=False).wait_for()
    if stage == "split":
        vocals = panel.get_by_role("radio", name="Vocals", exact=True)
        if not vocals.is_checked():
            vocals.click()
        if not vocals.is_checked():
            raise ValueError("未选中人声分轨")
        submit = panel.get_by_role("button", name="Separate Audio", exact=True)
    else:
        reference = panel.get_by_role("complementary", name="Reference Voice")
        reference.get_by_role("button", name="Select Voice Model", exact=True).click()
        dialog = page.get_by_role("dialog", name="Select Voice", exact=True)
        search_name = re.compile(r"^Search(?: Voice)?$", re.I)
        search = dialog.get_by_role("textbox", name=search_name).or_(
            dialog.get_by_role("searchbox", name=search_name))
        explore_tab = dialog.get_by_role("tab", name="Explore", exact=True)
        if explore_tab.is_visible():
            explore_tab.click()
        elif not search.is_visible():
            dialog.get_by_role("button", name="Explore", exact=True).click()
        search.fill(voice_id)
        icon = f'img[src*="{voice_id}"]'
        avatar = dialog.locator(icon)
        avatar.first.wait_for(state="visible")
        if avatar.count() != 1:
            raise ValueError("音色结果不唯一")
        card = avatar.locator("xpath=ancestor::*[.//button[normalize-space(.)='Use']][1]")
        use = card.get_by_role("button", name="Use", exact=True)
        if use.count() != 1:
            raise ValueError("找不到所选音色的唯一使用按钮")
        # Fish displays overlapping card controls at some screen sizes. Keyboard
        # activation uses the same accessible control as an interactive user.
        use.focus()
        use.press("Enter")
        dialog.wait_for(state="hidden")
        reference.locator(icon).first.wait_for(state="visible")
        submit = panel.get_by_role("button", name="Convert", exact=True)
    panel.get_by_text(re.compile(r"[\d,]+\s*/\s*[\d,]+\s+credits", re.I)).first.wait_for(timeout=12000)
    return submit, quote(panel)


def upload_identity(stage, source, voice):
    with source.open("rb") as f:
        dig = hashlib.file_digest(f, "sha256").hexdigest()
    suffix = source.suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
        raise ValueError("输入文件缺少可识别的音频扩展名")
    # Include the whole identity when matching a conversion, even for the same isolated vocal.
    identity = hashlib.sha256((stage + ":" + dig + ":" + (voice if stage == "convert" else "")).encode()).hexdigest()
    return identity, "cover-" + identity[:20] + suffix


def mp3_head(path):
    if not path.is_file() or path.is_symlink() or not 64 <= path.stat().st_size <= 160 * 1024**2:
        return False
    with path.open("rb") as f:
        header = f.read(4)
        return header.startswith(b"ID3") or (len(header) >= 2 and header[0] == 255 and header[1] & 224 == 224)


def ready_files(root, stage, cp):
    files = {}
    for key in OUTPUTS[stage]:
        p = root / ("fish-" + key + ".mp3")
        if not mp3_head(p) or key not in cp.get("outputs", {}):
            continue
        with p.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() == cp["outputs"][key]:
                files[key] = str(p)
    return files


def save_output(temp, root, cp, path, key):
    if not mp3_head(temp):
        return None
    dest = root / ("fish-" + key + ".mp3")
    with temp.open("rb") as f:
        checksum = hashlib.file_digest(f, "sha256").hexdigest()
    os.replace(temp, dest)
    cp.setdefault("outputs", {})[key] = checksum
    persist(path, cp)
    return str(dest)


def download_task_media(url, temp):
    # The brand-owned CDN works without forwarding the browser's credentials.
    from urllib.request import build_opener, HTTPRedirectHandler, Request
    class Direct(HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None
    try:
        with build_opener(Direct()).open(Request(url),timeout=35) as src, temp.open("wb") as out:
            size = 0
            while chunk := src.read(1024*1024):
                size += len(chunk)
                if size > 160*1024**2:
                    return False
                out.write(chunk)
        return True
    except (OSError, ValueError):
        return False


def retrieve(page, stage, root, cp, path, upload_name, receipt=None):
    """Only accept downloads marked for this upload and the expected kind of result."""
    files = ready_files(root, stage, cp)
    main = page.locator("main")
    stem = upload_name.rsplit(".", 1)[0]
    for key in OUTPUTS[stage]:
        if key in files:
            continue
        filename = PREFIXES[key] + stem + ".mp3"
        if stage == "split":
            name = re.compile(r"^Download " + re.escape(filename) + "$", re.I)
            item = main.get_by_role("button", name=name)
        else:
            # Voice Changer uses a generic Download button *inside* the row whose
            # visible label is the complete converted filename.
            label = main.get_by_text(re.compile("^" + re.escape(filename) + "$", re.I))
            row = label.locator("xpath=ancestor::*[.//button[@aria-label='Download']][1]")
            item = row.get_by_role("button", name="Download", exact=True)
        try:
            item.first.wait_for(state="visible", timeout=4000)
        except Exception:
            pass
        # Completed Voice Changer task details identify the exact official
        # output, independent of Chromium's CDP-wide download temp directory.
        artifact = receipt and receipt.get("converted_url")
        if stage == "convert" and artifact:
            with tempfile.TemporaryDirectory(dir=root) as d:
                temp = Path(d) / "output.mp3"
                if download_task_media(artifact,temp):
                    saved = save_output(temp,root,cp,path,key)
                    if saved:
                        files[key] = saved
                        continue
        if item.count() != 1 or not item.is_enabled():
            continue
        try:
            with page.expect_download(timeout=8000) as event:
                item.click(timeout=3000)
            download = event.value
        except Exception:
            continue
        if download.suggested_filename.casefold() != filename.casefold() or download.failure():
            continue
        with tempfile.TemporaryDirectory(dir=root) as d:
            temp = Path(d) / "track.mp3"
            try:
                download.save_as(temp)
            except Exception:
                continue
            saved = save_output(temp,root,cp,path,key)
            if saved:
                files[key] = saved
    if len(files) == len(OUTPUTS[stage]):
        return result("ready", "Fish 任务产物已下载。", cp, files=files)
    elapsed = time.time() - cp.get("task_observed_at", 0)
    if 0 <= elapsed < 90:
        return result("running", "正在等待 Fish 任务页返回下载项。", cp)
    if task_link(stage, cp.get("task_url")):
        return result("retryable", "Fish 的原任务暂未提供可校验的下载文件。", cp)
    return result("waiting_input", "请在此 Fish 任务页核对下载项，或导入该任务已下载的音轨。", cp)


def task_receipt(response, stage, cp, upload_name):
    """Read only the GET response for this exact task that Fish's own result page loads."""
    expected_url = task_link(stage, cp.get("task_url"))
    if not expected_url:
        return None
    task_id = parse_qs(urlsplit(expected_url).query)["taskId"][0]
    if (response.url != f"https://api.fish.audio/task/{task_id}"
            or response.request.method != "GET" or response.status != 200):
        return None
    data = response.json()
    state = data.get("state")
    if (data.get("_id") != task_id or not isinstance(state, str) or not state
            or data.get("type") != {"split":"audio-separation", "convert":"voice-changer"}[stage]
            or (data.get("parameters") or {}).get("file_name") != upload_name):
        return None
    if data.get("generate_error") or state.lower() in {"error","failed","failure","cancelled","canceled"}:
        return {"phase":"failed"}
    if state == "finished" and data.get("finished_at"):
        receipt = {"phase":"finished"}
        n = data.get("credit_count")
        if type(n) is int and n >= 0:
            receipt["credits"] = n
        expected = f"https://platform.r2.fish.audio/voice_changer_output/{task_id}/output.mp3"
        if stage == "convert" and data.get("result") == expected:
            receipt["converted_url"] = expected
        return receipt
    if (state == "processing" or (state != "finished" and "finished_at" in data)) and not data.get("finished_at"):
        return {"phase":"running"}
    return None


def web_page(page, stage, source, voice, root, cp, path, upload_name, allow_charge, job_id=None):
    receipt = {}
    def capture(response):
        try:
            info = task_receipt(response, stage, cp, upload_name)
        except Exception:
            # Fish may change its schema or return a network error. Keep the quote.
            return
        if not info:
            return
        receipt.update(info)
        if "credits" in info and cp.get("actual_credits") != info["credits"]:
            cp["actual_credits"] = info["credits"]
            persist(path, cp)
    page.on("response", capture)
    try:
        outcome = process_page(page, stage, source, voice, root, cp, path, upload_name, allow_charge, job_id, receipt)
        if receipt.get("phase") == "failed":
            return result("failed", "Fish 的本次任务已失败或取消。", cp)
        if receipt.get("phase") == "running" and outcome["state"] in ("waiting_input", "retryable"):
            return result("running", "Fish 正在处理本次任务。", cp)
        return outcome
    finally:
        page.remove_listener("response", capture)


def process_page(page, stage, source, voice, root, cp, path, upload_name, allow_charge, job_id, receipt):
    app = "https://fish.audio/app/" + TOOLS[stage] + "/"
    page.goto(cp.get("task_url") or app, wait_until="domcontentloaded", timeout=30000)
    if urlsplit(page.url).hostname != "fish.audio":
        return result("retryable", "专用浏览器尚未显示 Fish 工具网页。", cp)
    header = page.get_by_role("banner")
    header.get_by_role("heading", name="Stem Splitter" if stage == "split" else "Voice Changer", exact=True).wait_for(timeout=20000)
    if header.get_by_role("button", name="Login / Sign up").is_visible():
        return result("waiting_login", "请在专用浏览器登录 Fish Audio 后恢复此单。", cp)
    if cp.get("task_url"):
        # The application can briefly render the upload screen while fetching a job.
        page.locator("main").wait_for(state="visible")
        return retrieve(page, stage, root, cp, path, upload_name, receipt)
    if cp.get("attempted"):
        return result("uncertain", "此前已尝试提交。请从 Fish History 找到此文件的任务 URL 后恢复：" + upload_name, cp)
    submit, amounts = configure(page, stage, source, upload_name, voice)
    if amounts is None or amounts[0] <= 0:
        return result("waiting_input", "Fish 页面没有显示可核对的本次费用和余额。", cp)
    cp["quote_credits"] = amounts[0]
    if not allow_charge or amounts[1] < amounts[0] or not submit.is_enabled():
        return result("waiting_input", "Fish 已报价；请核对付费授权、账户额度及表单状态。", cp)
    cp["attempted"] = True
    if job_id:
        cp["charge_job_id"] = job_id
    persist(path, cp)
    submit.click(timeout=8000)
    try:
        page.wait_for_url(lambda url: task_link(stage, url) is not None, timeout=20000)
    except Exception:
        pass
    observed = task_link(stage, page.url)
    if observed:
        cp["task_url"] = observed
        cp["task_observed_at"] = time.time()
        persist(path, cp)
        return result("submitted", "Fish 已生成任务号。", cp)
    # Some versions present the result in place. Only a download with the job's
    # unique filename counts as success if there is no observable task ID.
    outcome = retrieve(page, stage, root, cp, path, upload_name)
    return outcome if outcome["state"] == "ready" else result("uncertain", "请从 Fish History 获取此文件的任务 URL：" + upload_name, cp)


def run_web(stage, work_dir, source, voice_id, profile, *, headless=True, allow_charge=False,
            executable_path=None, channel=None, task_url=None, job_id=None):
    """Return a JSON-safe checkpoint. Repeated calls never re-submit a charge."""
    if (stage not in TOOLS or (job_id is not None and not re.fullmatch("[a-f0-9]{24}", job_id))
            or (stage == "convert" and not re.fullmatch("[a-f0-9]{32}", voice_id or "", re.I))):
        return result("waiting_input", "请提供有效步骤及 Fish 模型 ID。")
    voice = voice_id.lower() if stage == "convert" else ""
    if not profile:
        return result("waiting_input", "请指定 Fish 专用浏览器配置目录。")
    root, profile, source = Path(work_dir).resolve(), Path(profile).expanduser().resolve(), Path(source).resolve()
    cp = {}
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = root / (".fish-web-" + stage + ".json")
        if not source.is_file() or not 0 < source.stat().st_size <= MAX_MB[stage] * 1024**2:
            return result("waiting_input", f"输入音频不存在或超过此网页的 {MAX_MB[stage]} MB 上限。")
        identity, upload_name = upload_identity(stage, source, voice)
        with locked(root / (".fish-web-" + stage + ".lock")):
            if path.exists():
                cp = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(cp, dict) or cp.get("identity") != identity:
                    return result("waiting_input", "此任务的输入、音色与现有记录不一致。")
            else:
                cp = {"identity": identity}
            if task_url:
                clean = task_link(stage, task_url)
                if not clean or (cp.get("task_url") and cp["task_url"] != clean):
                    return result("waiting_input", "任务 URL 与本步骤或已保存任务不一致。")
                cp.setdefault("task_observed_at", time.time())
                cp.update(task_url=clean, attempted=True)
                persist(path, cp)
            files = ready_files(root, stage, cp)
            if len(files) == len(OUTPUTS[stage]):
                return result("ready", "复用已校验的 Fish 任务产物。", cp, files=files)
            if cp.get("attempted") and not cp.get("task_url"):
                return result("uncertain", "请从 Fish History 找回任务 URL 后恢复：" + upload_name, cp)
            browser_args = interactive_browser_args(profile)
            endpoint = dedicated_cdp(profile, browser_args)
            if browser_args and not endpoint:
                return wait_for_browser(cp)
            try:
                from playwright.sync_api import sync_playwright
            except ImportError:
                return result("waiting_input", "请为翻唱运行环境安装 Playwright 和 Chromium。", cp)
            profile.mkdir(parents=True, exist_ok=True, mode=0o700)
            with locked(profile / ".paid-cover-browser.lock"), sync_playwright() as pw:
                if endpoint:
                    try:
                        browser = pw.chromium.connect_over_cdp(endpoint, timeout=8000)
                        page, guest = inspect_attached_pages(browser, upload_name)
                        if page is None and reload_crashed_fish_tab(browser):
                            return result("retryable", "Fish 标签页已崩溃，已请求重新载入原标签页。", cp)
                    except Exception as exc:
                        return browser_failure(exc, cp)
                    if page is None:
                        if guest:
                            return result("waiting_login", "Fish 网页显示登录按钮，请在专用窗口登录。", cp)
                        return result("retryable", "专用浏览器暂未显示可核实登录状态的 Fish 工具页。", cp)
                    # Leaving the Playwright client disconnects; the dedicated browser
                    # remains alive and preserves a tab-scoped Fish login between jobs.
                    return web_page(page, stage, source, voice, root, cp, path, upload_name, allow_charge, job_id)
                options = dict(headless=headless, locale="en-US", viewport={"width":1440,"height":1000},
                               accept_downloads=True)
                executable_path = executable_path or os.environ.get("FISH_WEB_EXECUTABLE")
                if executable_path:
                    options["executable_path"] = executable_path
                elif channel:
                    options["channel"] = channel
                try:
                    ctx = pw.chromium.launch_persistent_context(str(profile), **options)
                except Exception:
                    # The interactive browser can acquire Chromium's native lock
                    # after our first check. It does not take the worker's lock.
                    if interactive_browser_args(profile):
                        return wait_for_browser(cp)
                    raise
                try:
                    page = ctx.new_page()
                    page.set_default_timeout(8000)
                    return web_page(page, stage, source, voice, root, cp, path, upload_name, allow_charge, job_id)
                finally:
                    ctx.close()
    except BlockingIOError:
        return result("running", "专用浏览器或本次任务正被使用，稍后继续。", cp)
    except Exception as exc:
        return browser_failure(exc, cp if isinstance(cp, dict) else {})


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--stage", choices=TOOLS, required=True)
    cli.add_argument("--job-dir", required=True)
    cli.add_argument("--input", required=True)
    cli.add_argument("--voice-id", default=os.environ.get("HOSHINO_DEFAULT_VOICE_ID"),
                     help="Fish model ID for the conversion step (32 hex characters).")
    cli.add_argument("--profile", required=True)
    cli.add_argument("--executable")
    cli.add_argument("--task-url", help="Fish History 中该任务的完整网址")
    cli.add_argument("--allow-charge", action="store_true")
    args = cli.parse_args()
    print(json.dumps(run_web(args.stage, args.job_dir, args.input, args.voice_id, args.profile,
                             executable_path=args.executable, task_url=args.task_url,
                             allow_charge=args.allow_charge), ensure_ascii=False))
