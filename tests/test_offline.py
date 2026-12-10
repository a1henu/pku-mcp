"""离线测试：不需要北大账号，也不访问北大网站。"""
import base64
import io
import json
import os
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import anyio
import httpx
import pytest
import zxingcpp
from bs4 import BeautifulSoup
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import Image

from pku_mcp import auth, campus, server, setup_page, sync, updater

TOOLS = {"auth_setup", "auth_status", "otp_code", "course_list", "course_hide", "assignment_list",
         "assignment_detail", "assignment_submit", "announcement_list", "content_list", "attachment_download",
         "semester_sync", "schedule_list", "grade_list"}
PROMPTS = {"init_semester", "weekly_plan", "homework"}
SEED = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"


def qr_png(text: str) -> bytes:
    qr = zxingcpp.create_barcode(text, zxingcpp.BarcodeFormat.QRCode).to_image(scale=4)
    out = io.BytesIO()
    Image.frombytes("L", tuple(qr.shape[::-1]), bytes(memoryview(qr))).save(out, "PNG")
    return out.getvalue()


# ---- 动态口令 -------------------------------------------------------------

def test_totp_matches_rfc6238_vectors():
    seeds = {"SHA1": b"12345678901234567890", "SHA256": b"12345678901234567890123456789012",
             "SHA512": b"1234567890123456789012345678901234567890123456789012345678901234"}
    vectors = {59: ("94287082", "46119246", "90693936"), 1111111109: ("07081804", "68084774", "25091201"),
               20000000000: ("65353130", "77737706", "47863826")}
    for at, expected in vectors.items():
        for algorithm, code in zip(seeds, expected):
            otp = {"secret": base64.b32encode(seeds[algorithm]).decode(), "digits": 8, "period": 30,
                   "algorithm": algorithm}
            assert auth.totp(otp, at) == code


def test_parse_otp_uri_and_rejects_bad_input():
    otp = auth.parse_otp("otpauth://totp/iaaa.pku.edu.cn:2300000000?secret=GEZDGNBVGY3TQOJQ&issuer=iaaa.pku.edu.cn")
    assert otp == {"secret": "GEZDGNBVGY3TQOJQ", "digits": 6, "period": 30, "algorithm": "SHA1",
                   "label": "iaaa.pku.edu.cn:2300000000", "issuer": "iaaa.pku.edu.cn"}
    assert auth.parse_otp("gezd gnbv-gy3t qojq")["secret"] == "GEZDGNBVGY3TQOJQ"
    assert auth.parse_otp('{"secret": "GEZDGNBVGY3TQOJQ", "algorithm": "sha1", "digits": 6, "period": 30, '
                          '"issuer": "iaaa.pku.edu.cn", "label": "a"}')["algorithm"] == "SHA1"
    for bad in ("otpauth://hotp/x?secret=GEZDGNBVGY3TQOJQ", "not base32 !", "otpauth://totp/x?secret=A&secret=B",
                '{"code": 1}'):
        with pytest.raises(ValueError):
            auth.parse_otp(bad)


def test_qr_screenshot_decodes_to_otpauth_uri():
    uri = f"otpauth://totp/PKU:test?secret={SEED}&issuer=PKU"
    assert auth.read_qr(Image.open(io.BytesIO(qr_png(uri)))) == uri
    with pytest.raises(ValueError):
        auth.read_qr(Image.open(io.BytesIO(qr_png("https://example.com"))))


# ---- 页面解析 -------------------------------------------------------------

def test_chinese_times():
    assert campus.cn_time("2026年10月25日 星期日 下午11:59") == "2026-10-25T23:59:00+08:00"
    assert campus.cn_time("发布时间: 2026年9月6日 星期日 上午08时54分00秒 CST") == "2026-09-06T08:54:00+08:00"
    assert campus.cn_time("2026年12月1日 上午12:05") == "2026-12-01T00:05:00+08:00"
    assert campus.cn_time("2026年12月1日") is None


def test_timetable_cell_with_alternating_weeks():
    cell = campus.parse_cell("<font color='red'><b>示例课(主)<br>上课信息：1-16周 单周 理教101  教师：甲 <br>"
                             "考试信息：20270105 星期二 下午 <br>另一课(主)<br>上课信息：1-16周 双周 二教202  教师：乙,丙 "
                             "备注：第16周随堂考<br>考试信息： </b></font>")
    assert cell == [
        {"name": "示例课", "role": "主", "weeks": "1-16周", "parity": "单周", "location": "理教101", "teachers": "甲",
         "exam": {"raw": "20270105 星期二 下午", "date": "2027-01-05", "session": "下午"}},
        {"name": "另一课", "role": "主", "weeks": "1-16周", "parity": "双周", "location": "二教202",
         "teachers": "乙,丙", "note": "第16周随堂考"}]


def test_links_split_course_files_and_external_links():
    files, external = campus.links(BeautifulSoup(
        '<div><a href="/bbcswebdav/pid-1/xid-2_1">讲义.pdf</a><a href="https://github.com/x">模板</a>'
        '<img src="https://course.pku.edu.cn/bbcswebdav/xid-3_1" alt="图"><a href="javascript:void(0)">x</a></div>',
        "html.parser"))
    assert files == [{"name": "讲义.pdf", "url": "https://course.pku.edu.cn/bbcswebdav/pid-1/xid-2_1"},
                     {"name": "图", "url": "https://course.pku.edu.cn/bbcswebdav/xid-3_1"}]
    assert external == [{"title": "模板", "url": "https://github.com/x"}]


# ---- MCP stdio -------------------------------------------------------------

async def mcp_session(home: Path, check):
    params = StdioServerParameters(command=sys.executable, args=["-m", "pku_mcp", "serve"],
                                   env={"PKU_MCP_HOME": str(home)})
    async with stdio_client(params) as streams, ClientSession(*streams) as client:
        await client.initialize()

        async def call(name, args=None):
            result = await client.call_tool(name, args or {})
            assert not result.isError and result.structuredContent is not None, (name, result.content)
            return result.structuredContent

        await check(client, call)


def test_mcp_tools_guide_a_fresh_user_to_setup():
    async def check(client, call):
        assert {t.name for t in (await client.list_tools()).tools} == TOOLS
        assert {p.name for p in (await client.list_prompts()).prompts} == PROMPTS
        prompt = await client.get_prompt("init_semester", {"folder": "~/课程"})
        assert "semester_sync" in prompt.messages[0].content.text
        status = await call("auth_status")
        assert status["password_stored"] is False and "auth_setup" in status["next_step"]
        missing = await call("course_list")
        assert missing["status"] == "credentials_missing" and "auth_setup" in missing["next_step"]
        assert (await call("otp_code"))["status"] == "otp_missing"
        assert (await call("course_hide", {"course_id": "_1_1"}))["hidden_courses"] == ["_1_1"]

    with TemporaryDirectory() as home:
        anyio.run(mcp_session, Path(home), check)


def test_mcp_otp_code_uses_saved_seed_without_leaking_it():
    secret = {"secret": SEED, "digits": 6, "period": 30, "algorithm": "SHA1"}

    async def check(client, call):
        code = await call("otp_code")
        assert code["code"] == auth.totp(secret)
        assert SEED not in json.dumps(await call("auth_status"))

    with TemporaryDirectory() as home:
        (Path(home) / "secrets.json").write_text(json.dumps({"otp": json.dumps(secret)}))
        anyio.run(mcp_session, Path(home), check)


# ---- 本机配置页 -------------------------------------------------------------

def test_setup_command_prints_url_immediately(tmp_path):
    """Agent 常把 pku-mcp setup 放后台运行，地址必须立刻输出，不能等命令结束。"""
    import subprocess
    import threading
    proc = subprocess.Popen([sys.executable, "-m", "pku_mcp", "setup", "--no-browser"], stdout=subprocess.PIPE,
                            env={**os.environ, "PKU_MCP_HOME": str(tmp_path)}, text=True, encoding="utf-8")
    try:
        lines = []
        reader = threading.Thread(target=lambda: lines.append(proc.stdout.readline()), daemon=True)
        reader.start()
        reader.join(15)
        assert lines, "pku-mcp setup 没有立即输出配置页地址"
        line = lines[0]
        assert re.match(r"配置页：http://127\.0\.0\.1:\d+/\S{20,}", line), line
        assert httpx.get(line.removeprefix("配置页：").strip()).status_code == 200
    finally:
        proc.kill()
        proc.wait()


def test_setup_page_saves_account_and_otp(monkeypatch):
    def offline(*args):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(auth, "second_factor", offline)
    server = setup_page.start(open_browser=False)
    base = server.url
    origin = base.rsplit("/", 1)[0]
    with httpx.Client() as http:
        assert "pku-mcp · 本机配置" in http.get(base).text
        assert http.get(base + "/code").json()["ok"] is False  # 还没绑定令牌
        assert http.get(origin + "/").status_code == 404
        assert http.get(base, headers={"Host": "evil.example"}).status_code == 404
        assert http.post(base + "/account", json={"username": "x", "password": "y"},
                         headers={"Origin": "http://evil.example"}).status_code == 404

        reply = http.post(base + "/account", json={"username": "2300000000", "password": "s3cret"}).json()
        assert reply == {"ok": True, "otp_required": None}
        assert auth.credentials() == ("2300000000", "s3cret")
        assert "s3cret" not in http.get(base + "/status").text
        assert http.post(base + "/account", json={"username": "", "password": ""}).json()["ok"] is False

        image = "data:image/png;base64," + base64.b64encode(qr_png(f"otpauth://totp/PKU:t?secret={SEED}")).decode()
        reply = http.post(base + "/otp", json={"image": image}).json()
        assert reply["ok"] and re.fullmatch(r"\d{6}", reply["code"]) and auth.otp_status()["configured"]
        code = http.get(base + "/code").json()
        assert code["ok"] and re.fullmatch(r"\d{6}", code["code"]) and 0 <= code["remaining_seconds"] <= 30
        assert http.post(base + "/otp", json={"image": "data:image/png;base64,AAAA"}).json()["ok"] is False
        assert http.post(base + "/otp", json={"text": "not base32 !"}).json()["ok"] is False
    if os.name != "nt":
        assert oct(auth.SECRETS.stat().st_mode & 0o777) == "0o600"


def test_setup_page_reads_qr_from_clipboard(monkeypatch, tmp_path):
    from PIL import ImageGrab
    qr = Image.open(io.BytesIO(qr_png(f"otpauth://totp/PKU:clip?secret={SEED}")))
    copied_file = tmp_path / "qr.png"
    copied_file.write_bytes(qr_png(f"otpauth://totp/PKU:file?secret={SEED}"))

    def broken():
        raise NotImplementedError("wl-paste or xclip is required")

    server = setup_page.start(open_browser=False)
    with httpx.Client() as http:
        def read(clipboard):
            monkeypatch.setattr(ImageGrab, "grabclipboard", clipboard)
            return http.post(server.url + "/otp", json={"clipboard": True}).json()

        assert read(lambda: qr)["label"] == "PKU:clip"
        assert read(lambda: [str(tmp_path / "notes.txt"), str(copied_file)])["label"] == "PKU:file"
        assert "剪贴板里没有图片" in read(lambda: None)["error"]
        assert "选择图片文件" in read(broken)["error"]


def test_setup_page_script_is_valid_javascript(tmp_path):
    import shutil
    import subprocess
    node = shutil.which("node")
    if node is None:
        pytest.skip("没有 node")
    script = tmp_path / "page.js"
    script.write_text(re.search(r"<script>(.*)</script>", setup_page.PAGE, re.S)[1], encoding="utf-8")
    subprocess.run([node, "--check", str(script)], check=True)


# ---- 学期资料整理 -----------------------------------------------------------

def test_semester_sync_layout_and_incremental(monkeypatch, tmp_path):
    course = {"course_id": "_1_1", "name": "示例课", "term": "26-27学年第1学期", "current": True, "hidden": False}
    contents = {"fetched_at": "t", "items": [
        {"content_id": "_2_1", "title": "第一讲", "kind": "文件", "trail": "教学内容", "text": "",
         "attachments": [{"name": "讲义.pdf", "url": "https://course.pku.edu.cn/bbcswebdav/a"}], "links": []},
        {"content_id": "_3_1", "title": "作业1", "kind": "作业", "trail": "课程作业", "text": "",
         "due_at": "2099-11-20T23:59:00+08:00", "submitted": False,
         "attachments": [{"name": "题目.pdf", "url": "https://course.pku.edu.cn/bbcswebdav/b"},
                         {"name": "录像.mp4", "url": "https://course.pku.edu.cn/bbcswebdav/big"}], "links": []}]}
    notes = {"fetched_at": "t", "items": [{"title": "开课通知", "posted_at": "2026-09-01T08:00:00+08:00",
                                           "attachments": [], "links": []}]}
    fetched = []

    def fake_download(url, folder, max_bytes=None):
        if url.endswith("big"):
            return {"skipped": "too_large", "bytes": 500 << 20, "url": url}
        fetched.append(url)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{url[-1]}.pdf"
        path.write_bytes(b"pdf")
        return {"path": str(path), "sha256": "0" * 64, "bytes": 3, "reused": False}

    monkeypatch.setattr(campus, "courses", lambda **kw: {"items": [course]})
    monkeypatch.setattr(campus, "course_contents", lambda cid, refresh=False: contents)
    monkeypatch.setattr(campus, "announcements", lambda cid, limit=20: notes)
    monkeypatch.setattr(campus, "timetable", lambda: {"items": [
        {"weekday": "mon", "name": "示例课", "start_period": 1, "end_period": 2, "time": "08:00-09:50",
         "location": "理教101", "teachers": "甲", "weeks": "1-16周", "parity": "每周"}]})
    monkeypatch.setattr(campus, "download", fake_download)

    assert sync.sync(str(tmp_path), time_budget=-1)["done"] is False  # 时间用完时分批继续
    report = sync.sync(str(tmp_path))
    assert report["done"] and report["downloaded"] == ["示例课/资料/教学内容/第一讲/a.pdf", "示例课/作业/作业1/b.pdf"]
    assert report["skipped_large"] == [{"course": "示例课", "name": "录像.mp4", "mb": 500}]
    index = (tmp_path / "示例课" / "课程信息.md").read_text(encoding="utf-8")
    assert "周一 第1-2节（08:00-09:50）理教101" in index and "| 2099-11-20 23:59 | 作业1 | 未交 |" in index
    assert "[a.pdf](<资料/教学内容/第一讲/a.pdf>)" in index
    assert "[示例课](<示例课/课程信息.md>)" in (tmp_path / "README.md").read_text(encoding="utf-8")
    again = sync.sync(str(tmp_path))
    assert again["downloaded_count"] == 0 and len(fetched) == 2


# ---- IAAA keyVersion 与作业提交 ---------------------------------------------

def test_iaaa_token_sends_key_version_and_allows_missing_version(monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()
    auth.save_account("2300000000", "test-pass")
    posted = []

    def run_case(pubkey_payload):
        posted.clear()

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/isMobileAuthen.do"):
                return httpx.Response(200, json={"authenMode": "否", "success": True})
            if request.url.path.endswith("/getPublicKey.do"):
                return httpx.Response(200, json=pubkey_payload)
            if request.url.path.endswith("/oauthlogin.do"):
                from urllib.parse import parse_qs
                form = {k: v[0] for k, v in parse_qs(request.content.decode(), keep_blank_values=True).items()}
                posted.append(form)
                decrypted = private_key.decrypt(base64.b64decode(form["password"]), padding.PKCS1v15()).decode()
                assert decrypted == "test-pass"
                return httpx.Response(200, json={"success": True, "token": "tok-123"})
            raise AssertionError(request.url)

        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            return auth.iaaa_token(http, "blackboard", "http://course.pku.edu.cn/cb", force=True)

    assert run_case({"success": True, "key": pem, "version": "202612"}) == "tok-123"
    assert posted[-1]["keyVersion"] == "202612"

    assert run_case({"success": True, "key": pem}) == "tok-123"
    assert posted[-1]["keyVersion"] == ""


def _synthetic_upload_form_html(course_id="_1_1", content_id="_2_1"):
    inputs = "".join(
        f'<input type="hidden" name="{name}" value="val-{name}"/>'
        for name in campus.SUBMIT_FORM_FIELDS
    )
    return (
        f'<html><body><div id="contentPanel">到期日期 2026年12月20日 星期日 下午11:59</div>'
        f'<form id="uploadAssignmentFormId">{inputs}</form></body></html>'
    )


def _synthetic_view_html(submitted=False, filename="2300000000-示例-hw1.pdf"):
    if not submitted:
        return '<html><body><div id="contentPanel">到期日期 2026年12月20日 星期日 下午11:59</div></body></html>'
    return (
        '<html><body><div id="contentPanel">'
        '到期日期 2026年12月20日 星期日 下午11:59'
        '<h3 id="currentAttempt_label">尝试 26-12-10 上午11:45</h3>'
        f'<ul id="currentAttempt_submissionList"><li><a href="/bbcswebdav/x">{filename}</a></li></ul>'
        '<input id="aggregateGrade" value="95"/>'
        '<span id="aggregateGrade_pointsPossible">/100</span>'
        '</div></body></html>'
    )


def test_submit_assignment_preview_confirm_and_errors(monkeypatch, tmp_path):
    hw = tmp_path / "2300000000-示例-hw1.pdf"
    hw.write_bytes(b"%PDF-1.4\nhello")
    empty = tmp_path / "empty.pdf"
    empty.write_bytes(b"")

    state = {"submitted": False, "posts": []}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.params.get("mode") == "view":
            return httpx.Response(200, text=_synthetic_view_html(submitted=state["submitted"], filename=hw.name))
        if request.method == "GET" and request.url.params.get("action") == "newAttempt":
            if state.get("closed"):
                return httpx.Response(200, text="<html><body>已达最大提交次数</body></html>")
            return httpx.Response(200, text=_synthetic_upload_form_html())
        if request.method == "POST" and request.url.params.get("action") == "submit":
            body = request.content.decode("utf-8", "replace")
            state["posts"].append((dict(request.headers), body))
            if state.get("server_error"):
                return httpx.Response(200, text="尝试呈现错误页面时发生严重的内部错误")
            state["submitted"] = True
            return httpx.Response(200, text="<html><body>提交成功</body></html>")
        raise AssertionError((request.method, str(request.url)))

    mock_http = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(campus.bb, "http", mock_http)
    # 预先写入课程缓存，确认提交后会清理该缓存
    cache_file = auth.HOME / "cache" / "course-_1_1.json"
    auth.write_private(cache_file, {"cached_at": 9999999999, "data": {}})

    # 1. 预检：不发 POST
    preview = campus.submit_assignment("_1_1", "_2_1", hw, comment="备注", confirm=False)
    assert preview["status"] == "preview" and preview["can_submit"] is True
    assert preview["file"]["name"] == hw.name and preview["file"]["mime_type"] == "application/pdf"
    assert preview["comment_length"] == 2 and not state["posts"]
    assert cache_file.exists()

    # 2. 真实提交：发 multipart POST、清缓存、复查已交
    receipt = campus.submit_assignment("_1_1", "_2_1", hw, text="正文", comment="备注", confirm=True)
    assert receipt["status"] == "submitted" and receipt["verified"] is True
    assert receipt["assignment"]["submitted"] is True
    assert receipt["assignment"]["submitted_files"] == [hw.name]
    assert receipt["assignment"]["grade"] == "95"
    assert not cache_file.exists()
    assert len(state["posts"]) == 1
    headers, body = state["posts"][0]
    assert headers.get("origin") == campus.BB
    assert 'name="blackboard.platform.security.NonceUtil.nonce"' in body
    assert 'name="dispatch"\r\n\r\nsubmit' in body
    assert f'name="newFile_LocalFile0"; filename="{hw.name}"' in body
    assert "Content-Type: application/pdf" in body
    assert "val-attempt_id" in body

    # 3. 实时查看单项作业详情
    inspected = campus.assignment_inspect("_1_1", "_2_1")
    assert inspected["can_submit"] is True and inspected["submitted_files"] == [hw.name]

    # 4. 异常分支：缺失文件、空文件、表单关闭、服务端报错
    with pytest.raises(FileNotFoundError):
        campus.submit_assignment("_1_1", "_2_1", tmp_path / "missing.pdf")
    with pytest.raises(ValueError):
        campus.submit_assignment("_1_1", "_2_1", empty)

    state["closed"] = True
    closed_preview = campus.submit_assignment("_1_1", "_2_1", hw, confirm=False)
    assert closed_preview["status"] == "cannot_submit" and closed_preview["can_submit"] is False
    with pytest.raises(RuntimeError):
        campus.submit_assignment("_1_1", "_2_1", hw, confirm=True)

    state["closed"] = False
    state["server_error"] = True
    with pytest.raises(RuntimeError):
        campus.submit_assignment("_1_1", "_2_1", hw, confirm=True)


# ---- 版本检查与自更新 -------------------------------------------------------

def test_updater_version_comparison_and_cache(monkeypatch):
    assert updater.is_newer("v0.5.0", "0.4.1") is True
    assert updater.is_newer("0.10.0", "0.4.9") is True
    assert updater.is_newer("v0.4.1", "0.4.1") is False
    assert updater.is_newer("0.4.0", "0.4.1") is False

    monkeypatch.delenv("PKU_MCP_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(updater, "current_version", lambda: "0.4.0")
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return httpx.Response(200, request=httpx.Request("GET", url), json={
            "tag_name": "v0.4.1",
            "html_url": "https://github.com/a1henu/pku-mcp/releases/tag/v0.4.1",
            "name": "v0.4.1：新增版本检查",
        })

    monkeypatch.setattr(httpx, "get", fake_get)
    first = updater.check_update()
    assert first is not None and first["latest"] == "0.4.1" and first["current"] == "0.4.0"
    assert first["cli"] == "pku-mcp update"
    # 24 小时缓存内不再请求 GitHub
    second = updater.check_update()
    assert second == first and len(calls) == 1

    # 禁用环境变量跳过检查
    monkeypatch.setenv("PKU_MCP_NO_UPDATE_CHECK", "1")
    assert updater.check_update() is None

    # 断网静默失败，保留此前已知更新或返回 None
    monkeypatch.delenv("PKU_MCP_NO_UPDATE_CHECK", raising=False)
    def offline(url, **kwargs):
        raise httpx.ConnectError("offline")
    monkeypatch.setattr(httpx, "get", offline)
    # 强制检查失败时回退到上次成功缓存的提示，不抛异常
    fallback = updater.check_update(force=True)
    assert fallback is not None and fallback["latest"] == "0.4.1"


def test_login_failed_attaches_update_notice_and_run_update(monkeypatch):
    monkeypatch.setattr(updater, "current_version", lambda: "0.4.0")
    monkeypatch.setattr(updater, "check_update", lambda force=False: {
        "current": "0.4.0", "latest": "0.4.1",
        "release_url": "https://github.com/a1henu/pku-mcp/releases/tag/v0.4.1",
        "cli": "pku-mcp update", "command": updater.UPDATE_COMMAND,
    })

    # auth_status 携带版本与更新提示
    st = anyio.run(server.auth_status)
    assert st["version"] == "0.4.0" and st["update_available"]["latest"] == "0.4.1"

    # login_failed 时 next_step 优先提示更新
    def fail_courses(*args, **kwargs):
        raise auth.AuthError("login_failed", "IAAA E01")
    monkeypatch.setattr(campus, "courses", fail_courses)
    err = anyio.run(server.course_list)
    assert err["status"] == "login_failed"
    assert err["update_available"]["latest"] == "0.4.1"
    assert "pku-mcp update" in err["next_step"]

    # run_update 调用 uv tool install --reinstall --refresh
    ran = []
    monkeypatch.setattr(updater.shutil, "which", lambda name: "/usr/local/bin/uv")
    class DummyProc:
        returncode = 0
    monkeypatch.setattr(updater.subprocess, "run", lambda cmd: ran.append(cmd) or DummyProc())
    assert updater.run_update(python="3.12") == 0
    assert ran == [["/usr/local/bin/uv", "tool", "install", "--reinstall", "--refresh",
                    "--python", "3.12", updater.INSTALL_URL]]
