#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键更新 GitHub Actions Secret `WB_AUTH_FILE`（在本机终端运行）。

    python3 scripts/update_secret.py              # 直接写入 GitHub
    python3 scripts/update_secret.py --dry-run    # 只检查，不写入

为什么需要这个脚本
------------------
Secret 里存的是 accessToken 的**静态快照**，有效期约 30 天。本机桌面端会
自动续期，但云端 Secret 不会跟着变，过期后签到与猫猫旅行会同时返回 401。
所以每 30 天要重跑一次本脚本。

流程
----
  1. 读本机 WorkBuddy 登录态 → 提取 accessToken / uid / domain
  2. 解析 JWT exp，确认凭证有效并打印到期日
  3. 从 git credential manager（或 GH_TOKEN 环境变量）取 GitHub 凭证
  4. 用仓库公钥做 SealedBox 加密 → PUT 写入 Secret
  5. 失败时降级：把 base64 写入 WB_AUTH_FILE.txt，提示网页粘贴

安全约束
--------
  * accessToken、GitHub PAT、加密前的 base64 全程不打印、不进日志、不进仓库。
  * 不使用 gh CLI，也不需要把任何值贴到聊天窗口。
  * 本地副本 WB_AUTH_FILE.txt 以 0600 写入，且已被 .gitignore 忽略。
"""

import argparse
import base64
import datetime
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
# signin.py 位于仓库根目录，需一并加入模块搜索路径
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# 复用 signin.py 的登录态加载与解密链：WorkBuddy 5.11.3 起 accessToken
# 是 sym-v1（AES-GCM）加密信封，必须由客户端运行时解密；refresh_secret.py
# 只认明文，遇到加密凭据会直接拒绝，故这里改走 signin.py。
import signin  # noqa: E402


def find_auth_file():
    path, _ = signin.find_auth_file()
    return path


def load_credentials(auth_path):
    """返回 (明文 accessToken, uid, enterpriseId, domain)。

    resolve_session() 内部会调用 WorkBuddy Electron 运行时解密 sym-v1，
    明文 token 只在本进程内存中流转，不落盘、不打印。
    """
    session = signin.load_session_retry(auth_path)
    resolved = signin.resolve_session(session)  # sym-v1 -> plaintext
    auth = resolved["auth"]
    account = resolved.get("account") or {}
    token = auth.get("accessToken")
    uid = account.get("uid")
    if not token or not uid:
        raise SystemExit("登录态文件结构异常：缺少 accessToken 或 uid")
    return token, uid, account.get("enterpriseId") or "", auth.get("domain") or ""


def to_auth_payload(token, uid, enterprise_id, domain):
    """组装成 signin.py 期望的 session 结构（与 refresh_secret 一致）。"""
    return {
        "auth": {"accessToken": token, "domain": domain},
        "account": {"uid": uid, "enterpriseId": enterprise_id},
    }

try:
    from nacl import encoding as nacl_encoding, public as nacl_public
except ImportError:
    nacl_encoding = nacl_public = None

API = "https://api.github.com"
DEFAULT_SECRET = "WB_AUTH_FILE"


def ensure_nacl():
    """PyNaCl 用于 GitHub Secrets 的 SealedBox 加密；缺失时尝试自动安装。"""
    global nacl_encoding, nacl_public
    if nacl_public is not None:
        return True
    print("[update] 缺少 PyNaCl，正在安装…")
    try:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "pynacl", "-q",
             "--disable-pip-version-check"],
            timeout=180, capture_output=True,
        )
        from nacl import encoding as enc, public as pub
        nacl_encoding, nacl_public = enc, pub
        return True
    except Exception:
        return False


def infer_repo():
    """从 git remote origin 推断 owner/repo。"""
    try:
        out = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
        m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$", out)
        if m:
            return m.group(1) + "/" + m.group(2)
    except Exception:
        pass
    return ""


def github_token():
    """取 GitHub 凭证，绝不回显。优先环境变量，其次 git credential manager。"""
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        val = (os.environ.get(name) or "").strip()
        if val:
            return val
    try:
        proc = subprocess.run(
            ["git", "credential", "fill"],
            input="protocol=https\nhost=github.com\n\n",
            capture_output=True, text=True, timeout=20,
        )
        for line in proc.stdout.splitlines():
            if line.startswith("password="):
                return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return ""


def api(method, path, token, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        API + path, data=data, method=method,
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "wb-signin-update-secret",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
        return resp.status, (json.loads(raw) if raw else {})


def describe_expiry(token):
    """返回 (剩余天数, 到期时间字符串, exp时间戳)；非 JWT 时返回 (None,None,None)。"""
    try:
        seg = token.split(".")[1]
        seg += "=" * (-len(seg) % 4)
        exp = int(json.loads(base64.urlsafe_b64decode(seg))["exp"])
        when = datetime.datetime.fromtimestamp(exp)
        days = round((when - datetime.datetime.now()).total_seconds() / 86400)
        return days, when.strftime("%Y-%m-%d %H:%M"), exp
    except Exception:
        return None, None, None


def save_local_copy(encoded, repo_root):
    """降级时把值写到本地文件，供 notepad 打开后网页粘贴。"""
    path = os.path.join(repo_root, "WB_AUTH_FILE.txt")
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(encoded)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass
    return path


def fallback(encoded, repo_root, secret, reason):
    path = save_local_copy(encoded, repo_root)
    print()
    print("[update] 自动写入未完成：", reason)
    print("[update] 已改用手粘贴方式，凭证文件：", path)
    print(f"[update] 打开它 → 全选复制 → Settings → Secrets → {secret} → Update")
    print("[update] 复制完请清空剪贴板。")
    return 2


def main():
    ap = argparse.ArgumentParser(description="一键更新 WB_AUTH_FILE Secret")
    ap.add_argument("--repo", help="owner/repo，默认从 git remote 推断")
    ap.add_argument("--secret", default=DEFAULT_SECRET)
    ap.add_argument("--auth-file", help="显式指定登录态 JSON（默认自动定位）")
    ap.add_argument("--dry-run", action="store_true", help="只检查，不写入")
    args = ap.parse_args()

    repo_root = os.path.dirname(HERE)

    # ---------- 1. 读本机登录态 ----------
    auth_path = args.auth_file or find_auth_file()
    if not auth_path or not os.path.isfile(auth_path):
        raise SystemExit("未找到 WorkBuddy 登录态文件。请先打开一次桌面端确认已登录，"
                         "或用 --auth-file 指定路径。")
    token, uid, enterprise_id, domain = load_credentials(auth_path)
    payload = to_auth_payload(token, uid, enterprise_id, domain)
    encoded = base64.b64encode(
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
    ).decode("ascii")

    days, expiry, _ = describe_expiry(token)
    print("[update] 登录态文件 :", auth_path)
    print("[update] 解密方式   : 运行时解密（sym-v1 / 明文通用）")
    print("[update] uid        :", uid)
    print("[update] domain     :", domain or "<none>")
    if expiry:
        print(f"[update] 凭证有效期 : 至 {expiry}（剩余 {days} 天）")
        if days <= 0:
            raise SystemExit("该 accessToken 已过期。请先打开一次桌面端让它续期，再重跑本脚本。")
    else:
        print("[update] 凭证有效期 : 无法解析（非 JWT），继续")

    repo = args.repo or infer_repo()
    if not repo:
        raise SystemExit("无法推断仓库，请用 --repo owner/repo 指定。")
    print("[update] 目标仓库   :", repo)
    print("[update] Secret 名  :", args.secret)

    if args.dry_run:
        print("[update] dry-run：以上检查通过，未写入。")
        return 0

    # ---------- 2. GitHub 凭证与公钥 ----------
    token = github_token()
    if not token:
        return fallback(encoded, repo_root, args.secret,
                        "取不到 GitHub 凭证（git credential manager 与 GH_TOKEN 均为空）")
    if not ensure_nacl():
        return fallback(encoded, repo_root, args.secret,
                        "PyNaCl 不可用，无法加密（可手动执行 pip install pynacl 后重跑）")

    secret_path = f"/repos/{repo}/actions/secrets"
    try:
        status, pub = api("GET", secret_path + "/public-key", token)
        public_key, key_id = pub["key"], pub["key_id"]
    except urllib.error.HTTPError as exc:
        return fallback(encoded, repo_root, args.secret,
                        f"读取仓库公钥失败 HTTP {exc.code}（PAT 可能缺少 Secrets 权限）")
    except Exception as exc:
        return fallback(encoded, repo_root, args.secret,
                        f"读取仓库公钥失败 {type(exc).__name__}")

    # ---------- 3. 加密并写入 ----------
    try:
        box = nacl_public.SealedBox(
            nacl_public.PublicKey(public_key.encode("ascii"),
                                  nacl_encoding.Base64Encoder())
        )
        encrypted = base64.b64encode(box.encrypt(encoded.encode("utf-8"))).decode("ascii")
        status, _ = api("PUT", secret_path + "/" + args.secret, token,
                        {"encrypted_value": encrypted, "key_id": key_id})
        if status not in (201, 204):
            raise RuntimeError(f"非预期状态码 {status}")
    except urllib.error.HTTPError as exc:
        return fallback(encoded, repo_root, args.secret,
                        f"写入 Secret 失败 HTTP {exc.code}")
    except Exception as exc:
        return fallback(encoded, repo_root, args.secret,
                        f"写入 Secret 失败 {type(exc).__name__}")

    # ---------- 4. 回读确认 ----------
    try:
        _, meta = api("GET", secret_path + "/" + args.secret, token)
        print("[update] ✓ 已写入，updated_at =", meta.get("updated_at", "<未知>"))
    except Exception:
        print("[update] ✓ 已写入（回读元数据失败，不影响结果）")

    # 本地副本与云端保持一致；该文件已被 .gitignore 忽略
    save_local_copy(encoded, repo_root)
    if expiry:
        nxt = (datetime.datetime.strptime(expiry, "%Y-%m-%d %H:%M")
               - datetime.timedelta(days=7)).strftime("%Y-%m-%d")
        print(f"[update] 建议在 {nxt} 前再跑一次本脚本（到期前 7 天）。")
    print("[update] 完成。全程未回显任何凭证值。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
