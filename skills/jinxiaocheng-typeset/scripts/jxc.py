"""锦小橙排版 v1 的独立命令行示例。只需要 Python 标准库，不读取工作台浏览器会话。"""

import argparse
import hashlib
import http.client
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Error(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(f"{status} {message}")


class Client:
    def __init__(self, path, site):
        url = urllib.parse.urlsplit(site)
        if (
            url.scheme != "https"
            or url.username
            or url.password
            or not url.hostname
            or url.path not in ("", "/")
            or url.query
            or url.fragment
        ):
            raise ValueError("请指定工作台 HTTPS 根地址")
        self.root = site.rstrip("/") + "/_local/workbench/ai/typeset/v1/"
        self.key = Path(path).read_text().strip()
        if not re.fullmatch(r"jxc1_[A-Za-z0-9_-]{43}", self.key):
            raise ValueError("凭证文件格式不正确")
        self.http = urllib.request.build_opener(NoRedirect)

    def call(self, resource, payload=None, binary=False):
        if not re.fullmatch(
            r"(me|jobs(\?cursor=[a-f0-9]{32}|/[a-f0-9]{32}(/[a-z-]+(/[a-f0-9]{64})?)?)?)",
            resource,
        ):
            raise ValueError("请输入此应用支持的相对路径")
        data = (
            json.dumps(payload, ensure_ascii=False).encode()
            if payload is not None
            else None
        )
        req = urllib.request.Request(
            self.root + resource,
            data,
            headers={
                "Authorization": "Bearer " + self.key,
                "Accept": "application/octet-stream" if binary else "application/json",
                "Content-Type": "application/json",
                "User-Agent": "JXC-Typeset-Example/1.0",
            },
        )
        # 只对读取、无副作用试排和带相同操作号的保存做有限次退避。
        for i in range(4):
            try:
                with self.http.open(req, timeout=100) as response:
                    if binary:
                        if "attachment" not in response.headers.get(
                            "Content-Disposition", ""
                        ):
                            raise Error(502, "原件响应格式不正确")
                        return response.read()
                    value = json.load(response)
                    if not isinstance(value, dict) or "data" not in value:
                        raise ValueError("工作台返回格式无效")
                    if value.get("code") != 0:
                        raise Error(502, value.get("message", "响应无效"))
                    return value["data"]
            except urllib.error.HTTPError as e:
                try:
                    message = json.loads(e.read()).get("message")
                except (ValueError, AttributeError):
                    message = "网关未返回 JSON"
                if e.code not in (429, 502, 503, 504) or i == 3:
                    raise Error(e.code, message) from None
                delay = e.headers.get("Retry-After", "")
            except (OSError, ValueError, http.client.IncompleteRead) as e:
                if i == 3:
                    raise Error(503, type(e).__name__) from None
                delay = ""
            time.sleep(max(2**i, min(30, int(delay)) if delay.isdigit() else 0))

    def jobs(self):
        cursor = ""
        seen = set()
        cursors = set()
        while True:
            page = self.call("jobs" + ("?cursor=" + cursor if cursor else ""))
            for row in page["records"]:
                if row["ticketId"] in seen:
                    raise Error(409, "工单分页重复，已停止")
                seen.add(row["ticketId"])
                yield row
            if not page["next"]:
                return
            cursor = page["next"]
            if cursor in cursors:
                raise Error(409, "工单游标未向前移动，已停止")
            cursors.add(cursor)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", help="init、list 或接口相对路径")
    parser.add_argument("--key", default="client.key")
    parser.add_argument("--site", default=os.environ.get("JXC_SITE"))
    parser.add_argument("--json", type=Path, help="POST 请求文件")
    parser.add_argument("--out", type=Path)
    a = parser.parse_args()
    if a.path == "init":
        token = "jxc1_" + secrets.token_urlsafe(32)
        # 标准输出只显示授权用指纹。禁止覆盖已有凭证。
        with os.fdopen(
            os.open(a.key, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "w"
        ) as f:
            f.write(token + "\n")
        print(hashlib.sha256(token.encode()).hexdigest())
        return
    if not a.site:
        parser.error("需要设置 JXC_SITE 或指定 --site")
    client = Client(a.key, a.site)
    binary = "/attachments/" in a.path
    if binary and not a.out:
        parser.error("原件下载必须指定 --out")
    body = json.loads(a.json.read_text()) if a.json else None
    value = (
        list(client.jobs()) if a.path == "list" else client.call(a.path, body, binary)
    )
    output = (
        value
        if binary
        else (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()
    )
    if a.out:
        with os.fdopen(
            os.open(a.out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
        ) as f:
            f.write(output)
    else:
        print(output.decode())


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, Error) as e:
        raise SystemExit(str(e)) from None
