# -*- coding: utf-8 -*-
"""九号登录诊断工具
=================
不做任何"美化"，把 ninecli 每一步的真实命令、耗时、退出码、服务端原文全部打印出来，
用来判断登录到底卡在哪一步。

用法：双击「诊断登录.bat」，或
      Runtime\\python.exe diag_login.py
"""
import getpass
import os
import socket
import subprocess
import sys
import time

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = os.path.dirname(os.path.abspath(__file__))
NINE = os.path.join(ROOT, "Runtime", "Scripts", "ninecli.exe")
HOME = os.path.join(os.path.expanduser("~"), ".ninebot-monitor")
CFG = os.path.join(HOME, "ninecli-data")
LOG = os.path.join(HOME, "monitor.log")

BAR = "=" * 70


def ok(m):
    print("  [OK] " + m)


def bad(m):
    print("  [!!] " + m)


def info(m):
    print("  ..  " + m)


def step(n, m):
    print()
    print(f"--- 步骤 {n}: {m} " + "-" * max(0, 40 - len(m)))


def run_cli(args, timeout=45):
    """执行 ninecli，返回 (rc, stdout, stderr, 耗时)。密码自动打码显示。"""
    cmd = [NINE, "--config", CFG] + args
    shown = []
    hide_next = False
    for a in cmd:
        shown.append("***" if hide_next else a)
        hide_next = a in ("-p", "--password")
    print("  命令: " + " ".join(shown))
    t0 = time.time()
    try:
        p = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired:
        dt = time.time() - t0
        bad(f"超时：{dt:.1f} 秒没有返回（上限 {timeout} 秒）—— 卡在「请求服务端」这一步")
        return -1, "", f"timeout after {timeout}s", dt
    except FileNotFoundError:
        bad(f"找不到 ninecli：{NINE}")
        return -2, "", "ninecli not found", time.time() - t0
    dt = time.time() - t0
    out, err = p.stdout or "", p.stderr or ""
    print(f"  耗时: {dt:.1f}s    退出码: {p.returncode}")
    print("  stdout: " + (repr(out) if out.strip() else "(空)"))
    print("  stderr: " + (repr(err) if err.strip() else "(空)"))
    return p.returncode, out, err, dt


def explain(err, out):
    t = f"{err}\n{out}".lower()
    if "90202" in t or "send code need verify" in t:
        return ("九号服务端要求先完成人机验证（resultCode 90202），短信验证码根本没有发出去。\n"
                "     ninecli 0.1.7 没有实现这个验证流程 —— 短信登录这条路当前走不通。\n"
                "     可行办法：用「密码登录」；或先在手机「九号出行」App 里登录一次，再来试。")
    if "missing access_token" in t:
        return "服务端响应里没有 token：账号或密码不对，或该账号被风控。"
    if "tokens.json not found" in t:
        return "本地还没有登录凭证。"
    if not t.strip():
        return ("ninecli 什么也没返回（stdout / stderr 都是空），退出码却是 0。\n"
                "     典型表现：服务端拒绝了请求，ninecli 又把原因吞掉了。")
    return "见上面的 stderr 原文。"


def main():
    print(BAR)
    print(" 九号登录诊断")
    print(BAR)

    # ---------- 环境 ----------
    step(1, "环境检查")
    info(f"Python: {sys.version.split()[0]}  ({sys.executable})")
    if os.path.exists(NINE):
        sz = os.path.getsize(NINE) / 1024 / 1024
        mt = time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(NINE)))
        ok(f"ninecli: {NINE}  ({sz:.1f} MB, {mt})")
    else:
        bad(f"ninecli 不存在: {NINE}")
        print("\n请先执行: Runtime\\python.exe -m pip install ninecli")
        return
    info(f"配置目录: {CFG}  {'存在' if os.path.isdir(CFG) else '不存在'}")
    tok = os.path.join(CFG, "tokens.json")
    info(f"登录凭证: {'已存在' if os.path.exists(tok) else '不存在（当前未登录）'}")

    # ---------- 网络 ----------
    step(2, "网络连通性（九号账号服务器）")
    host = "api-passport-bj.ninebot.com"
    try:
        ip = socket.gethostbyname(host)
        ok(f"DNS 解析 {host} -> {ip}")
    except Exception as e:
        bad(f"DNS 解析 {host} 失败: {e}")
    try:
        t0 = time.time()
        with socket.create_connection((host, 443), timeout=6):
            ok(f"TCP 443 连接成功（{(time.time()-t0)*1000:.0f} ms）")
    except Exception as e:
        bad(f"TCP 443 连接失败: {e}")
    for k in ("HTTP_PROXY", "HTTPS_PROXY"):
        v = os.environ.get(k)
        if v:
            info(f"环境变量 {k}={v}（ninecli 是 Go 程序，会自动走这个代理）")

    # ---------- 动作 ----------
    print()
    print("请选择要诊断的登录方式：")
    print("  1) 短信验证码登录（会真的向手机发一条短信）")
    print("  2) 密码登录（需要输入密码，屏幕不回显）")
    print("  3) 只做上面的环境和网络检查")
    try:
        choice = input("输入 1 / 2 / 3 后回车: ").strip()
    except EOFError:
        choice = "3"

    if choice == "1":
        phone = input("手机号（不带 +86）: ").strip()
        area = input("区号，直接回车默认 +86: ").strip() or "+86"
        step(3, "发送验证码")
        rc, out, err, dt = run_cli(["login-code", "-a", area, "-m", phone])
        print()
        if "SMS sent" in out:
            ok("服务端已受理，短信应该到手机了。若仍收不到，检查手机是否拦截了通知类短信。")
        else:
            bad("验证码没有发出去：")
            print("     " + explain(err, out))

    elif choice == "2":
        acct = input("九号账号（手机号或昵称）: ").strip()
        area = input("区号，直接回车默认 +86: ").strip() or "+86"
        try:
            pwd = getpass.getpass("密码（不显示）: ")
        except Exception:
            pwd = input("密码（会显示）: ")
        step(3, "密码登录")
        rc, out, err, dt = run_cli(["login", "-a", area, "-u", acct, "-p", pwd])
        step(4, "校验登录结果（whoami）")
        rc2, out2, err2, dt2 = run_cli(["whoami"])
        print()
        if os.path.exists(tok):
            ok("tokens.json 已生成 —— 登录成功，可以打开监控程序了。")
        else:
            bad("没有生成 tokens.json —— 登录没有成功：")
            print("     " + explain(err or err2, out or out2))

    print()
    print(BAR)
    print("完整日志（含历次运行）:")
    print("  " + LOG)
    if os.path.exists(LOG):
        try:
            with open(LOG, "r", encoding="utf-8", errors="replace") as f:
                tail = f.readlines()[-12:]
            print("  最近 12 行:")
            for ln in tail:
                print("    " + ln.rstrip())
        except Exception:
            pass
    print(BAR)
    print("把上面的输出整段发给我，就能定位到底卡在哪一步。")
    try:
        input("按回车关闭窗口…")
    except EOFError:
        pass


if __name__ == "__main__":
    main()
