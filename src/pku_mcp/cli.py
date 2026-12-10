"""命令行入口 `pku-mcp`。

    pku-mcp serve                 启动 stdio MCP 服务（MCP 客户端调用；不带参数且不在终端里时同此）
    pku-mcp setup                 打开本机配置网页：学号密码、手机令牌、测试登录
    pku-mcp setup --terminal      改在终端里输入学号和密码（不回显）
    pku-mcp otp bind [--qr 图片 | --clipboard | --stdin] [--replace]
    pku-mcp otp code | otp status | otp unbind
    pku-mcp sync [--dest 目录]     整理本学期资料
    pku-mcp assignments [--all]   查看作业与 course_id / content_id
    pku-mcp submit <course_id> <content_id> <文件> [--yes]
    pku-mcp update [--check]      检查或更新到最新版本
    pku-mcp status | check [--force] | logout | forget
"""
import argparse
import getpass
import json
import os
import shutil
import sys
import tomllib
from pathlib import Path

from . import auth


def ask_secret(prompt: str, stdin: bool) -> str:
    if stdin or not sys.stdin.isatty():
        return sys.stdin.readline().strip()
    return getpass.getpass(prompt).strip()


def pku3b_credentials() -> tuple[str, str]:
    """读取本机已有 pku3b 的明文配置（只迁移一次，之后不再依赖 pku3b）。"""
    candidates = [os.environ.get("PKU3B_CONFIG"),
                  Path.home() / "Library/Application Support/org.sshwy.pku3b/cfg.toml",
                  Path.home() / ".config/pku3b/cfg.toml",
                  Path(os.environ.get("APPDATA", "~")) / "sshwy/pku3b/config/cfg.toml"]
    path = next((Path(p).expanduser() for p in candidates if p and Path(p).expanduser().is_file()), None)
    if path is None:
        raise SystemExit("没找到 pku3b 配置；改用 pku-mcp setup。")
    cfg = tomllib.loads(path.read_text(encoding="utf-8"))
    if not cfg.get("username") or not cfg.get("password"):
        raise SystemExit("pku3b 配置里没有明文学号和密码；改用 pku-mcp setup。")
    return cfg["username"], cfg["password"]


def setup(args) -> None:
    if args.from_pku3b or args.terminal or args.stdin:
        if args.from_pku3b:
            username, password = pku3b_credentials()
        else:
            username = args.username or input("学号/职工号: ").strip()
            password = ask_secret("IAAA 密码（输入不回显）: ", args.stdin)
        try:
            auth.save_account(username, password)
        except ValueError as e:
            raise SystemExit(str(e)) from None
        print(f"已保存 {username} 的账号到 {auth.SECRETS}。手机令牌：",
              "已绑定" if auth.otp_status()["configured"] else "未绑定（需要时运行 pku-mcp otp bind）")
        return
    from . import setup_page
    server = setup_page.start(open_browser=not args.no_browser)
    print(f"配置页：{server.url}\n浏览器没有自动打开的话，复制上面的地址打开。"
          "在页面里点「测试登录」成功后这里会自动退出（Ctrl+C 可提前退出）。", flush=True)
    try:
        done = setup_page.wait(server)
    except KeyboardInterrupt:
        done = False
    print("配置完成。" if done else "配置页已关闭。", json.dumps(auth.status(), ensure_ascii=False))


def otp_bind(args) -> None:
    if auth.get_secret("otp") and not args.replace:
        raise SystemExit("已有 OTP 密钥；确认要替换时加 --replace。")
    from PIL import Image, UnidentifiedImageError
    try:
        if args.qr:
            try:
                text = auth.read_qr(Image.open(Path(args.qr).expanduser()))
            except (OSError, UnidentifiedImageError):
                raise SystemExit(f"读不到图片 {args.qr}") from None
        elif args.clipboard:
            text = auth.read_qr(auth.clipboard_image())
        else:
            text = ask_secret("粘贴 otpauth:// 链接或 Base32 密钥（输入不回显）: ", args.stdin)
        otp = auth.save_otp(text)
    except ValueError as e:
        raise SystemExit(str(e)) from None
    code = auth.current_otp(min_valid=0)
    print(f"已保存 OTP（{otp.get('label') or '未命名'}，{otp['algorithm']}/{otp['digits']} 位/{otp['period']} 秒）。")
    print(f"当前口令 {code['code']}，剩 {code['remaining_seconds']} 秒。若北大绑定页要求输入口令，就填它。")


def mcp_command() -> list[str]:
    """MCP 客户端里应填写的启动命令（绝对路径）。"""
    exe = shutil.which("pku-mcp") or sys.argv[0]
    return [str(Path(exe).absolute()), "serve"]  # 不解析符号链接：保留 ~/.local/bin 这个稳定入口


def main() -> None:
    parser = argparse.ArgumentParser(prog="pku-mcp", description="北大教学网、课表、成绩的本地 MCP 服务")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="启动 stdio MCP 服务")
    p = sub.add_parser("setup", help="打开本机配置网页（或 --terminal 在终端输入）")
    p.add_argument("--terminal", action="store_true", help="在终端输入学号和密码")
    p.add_argument("--username")
    p.add_argument("--stdin", action="store_true", help="从标准输入读密码")
    p.add_argument("--from-pku3b", action="store_true", help="从本机 pku3b 明文配置迁移")
    p.add_argument("--no-browser", action="store_true", help="只打印配置页地址")
    otp = sub.add_parser("otp", help="手机令牌").add_subparsers(dest="action", required=True)
    p = otp.add_parser("bind", help="保存 OTP 密钥")
    p.add_argument("--qr")
    p.add_argument("--clipboard", action="store_true")
    p.add_argument("--stdin", action="store_true")
    p.add_argument("--replace", action="store_true")
    otp.add_parser("code")
    otp.add_parser("status")
    otp.add_parser("unbind")
    p = sub.add_parser("sync", help="整理本学期资料到本机")
    p.add_argument("--dest")
    p.add_argument("--max-file-mb", type=int, default=100)
    p = sub.add_parser("assignments", help="列出教学网作业与 course_id / content_id")
    p.add_argument("--course", help="只看指定 course_id")
    p.add_argument("--all", action="store_true", help="包含已提交作业")
    p.add_argument("--include-hidden", action="store_true", help="包含已隐藏课程")
    p.add_argument("--refresh", action="store_true", help="忽略缓存强制刷新")
    p.add_argument("--json", action="store_true", help="输出原始 JSON")
    p = sub.add_parser("submit", help="向教学网提交作业附件（默认先预检确认）")
    p.add_argument("course_id", help="课程 ID（如 _104194_1）")
    p.add_argument("content_id", help="作业内容 ID（如 _1733803_1）")
    p.add_argument("file", help="待提交的本地文件路径")
    p.add_argument("--text", default="", help="可选的在线提交正文")
    p.add_argument("--comment", default="", help="可选的提交附言")
    p.add_argument("-y", "--yes", action="store_true", help="跳过交互确认直接提交")
    p = sub.add_parser("update", help="检查更新或一键更新 pku-mcp 到最新版本")
    p.add_argument("--check", action="store_true", help="只检查是否有新版本，不执行安装")
    p.add_argument("--python", default="3.12", help="安装使用的 Python 版本（默认 3.12）")
    sub.add_parser("status", help="查看本机配置和 MCP 启动命令")
    p = sub.add_parser("check", help="用真实账号登录并读取数据")
    p.add_argument("--force", action="store_true", help="忽略失败冷却")
    sub.add_parser("logout", help="清除保存的登录会话")
    sub.add_parser("forget", help="删除保存的账号、OTP 和会话")
    args = parser.parse_args()

    if args.command is None and sys.stdin.isatty():
        parser.print_help()
    elif args.command in (None, "serve"):
        from .server import main as serve
        serve()
    elif args.command == "setup":
        setup(args)
    elif args.command == "otp" and args.action == "bind":
        otp_bind(args)
    elif args.command == "otp" and args.action == "code":
        print(auth.current_otp()["code"])
    elif args.command == "otp" and args.action == "status":
        print(json.dumps(auth.otp_status(), ensure_ascii=False))
    elif args.command == "otp" and args.action == "unbind":
        auth.set_secret("otp", None)
        print("已删除 OTP 密钥。")
    elif args.command == "sync":
        from .sync import sync
        while True:
            report = sync(args.dest, max_file_mb=args.max_file_mb, time_budget=600)
            print(f"新下载 {report['downloaded_count']} 个文件，跳过大文件 {len(report['skipped_large'])} 个，"
                  f"失败 {len(report['failed'])} 个")
            if report["done"]:
                break
        print(f"学期资料在 {report['root']}")
    elif args.command == "assignments":
        from . import campus
        data = campus.assignments(course_id=args.course, include_submitted=args.all,
                                  include_hidden=args.include_hidden, refresh=args.refresh)
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            for item in data["items"]:
                due = item.get("due_at") or item.get("deadline_raw") or "无截止"
                state = "已交" if item.get("submitted") else "未交"
                print(f"[{state}] {due} | {item['course']} | {item['title']}  ({item['course_id']} {item['content_id']})")
            if not data["items"]:
                print("没有符合条件的作业。")
    elif args.command == "submit":
        from . import campus
        preview = campus.submit_assignment(args.course_id, args.content_id, args.file,
                                           text=args.text, comment=args.comment, confirm=False)
        info = preview["file"]
        asg = preview["assignment"]
        print(f"课程/作业：{args.course_id} / {args.content_id}")
        print(f"截止时间：{asg.get('due_at') or asg.get('deadline_raw') or '未注明'}")
        print(f"已有尝试：{', '.join(asg.get('attempts') or []) or '无'}")
        print(f"待交文件：{info['name']}（{info['bytes']} 字节，SHA-256: {info['sha256'][:16]}…）")
        if not preview["can_submit"]:
            raise SystemExit(preview["message"])
        if not args.yes:
            if not sys.stdin.isatty():
                raise SystemExit("非交互终端提交请加 --yes 确认。")
            ans = input("确认提交该文件到教学网？[y/N] ").strip().lower()
            if ans not in ("y", "yes"):
                raise SystemExit("已取消提交。")
        receipt = campus.submit_assignment(args.course_id, args.content_id, args.file,
                                           text=args.text, comment=args.comment, confirm=True)
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
    elif args.command == "update":
        from . import updater
        upd = updater.check_update(force=True)
        if args.check:
            if upd:
                print(f"发现新版本：v{upd['latest']}（当前 v{upd['current']}）")
                if upd.get("title"):
                    print(f"说明：{upd['title']}")
                print(f"详情：{upd['release_url']}")
                print("运行 `pku-mcp update` 即可更新。")
            else:
                print(f"当前已是最新版本（v{updater.current_version()}）。")
            return
        if upd:
            print(f"正在更新：v{upd['current']} -> v{upd['latest']} …")
        else:
            print(f"正在从最新主分支重装 pku-mcp（当前 v{updater.current_version()}）…")
        code = updater.run_update(python=args.python)
        if code != 0:
            raise SystemExit(code)
        print("更新完成。请重启正在使用 pku-mcp 的 AI 应用以加载新版本。")
    elif args.command == "status":
        from . import updater
        info = {**auth.status(), "version": updater.current_version(), "mcp_command": mcp_command()}
        if upd := updater.check_update():
            info["update_available"] = upd
        print(json.dumps(info, ensure_ascii=False, indent=2))
    elif args.command == "check":
        from .campus import acceptance
        sys.exit(acceptance(force=args.force))
    elif args.command == "logout":
        auth.clear_sessions()
        print("已清除登录会话。")
    elif args.command == "forget":
        auth.set_secret("password", None)
        auth.set_secret("otp", None)
        auth.clear_sessions()
        auth.save_config(username=None)
        print("已删除账号、OTP 和会话。")


def run() -> None:
    try:
        main()
    except auth.AuthError as e:
        raise SystemExit(f"认证失败：{e}") from None
