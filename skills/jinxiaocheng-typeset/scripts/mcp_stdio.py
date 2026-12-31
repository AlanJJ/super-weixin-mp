"""将仅支持 stdio 的 MCP 客户端连接到锦小橙受托排版服务。只用标准库。"""

import argparse
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from jxc import Client

MAX_REQUEST = 4 << 20
MAX_RESPONSE = 32 << 20
READ_TOOLS = frozenset(
    {
        "typeset_status",
        "list_jobs",
        "read_job",
        "read_prior_inputs",
        "list_styles",
        "get_aesthetics",
        "review_aesthetics",
        "search_materials",
        "inspect_material",
        "preview_materials",
        "apply_material",
        "reference_styles",
        "recommend_articles",
        "parse_source",
        "read_attachment",
        "view_image",
        "read_canvas",
        "preview_layout",
        "inspect_layout",
        "render_proof",
        "read_save_receipt",
    }
)


def failure(ident, message, code=-32000):
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}


def exchange(client, line, version):
    # host 和凭证只从本机启动参数取得，不受消息、工单、外部文档控制。不跟随重定向。
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Authorization": "Bearer " + client.key,
    }
    if version:
        headers["MCP-Protocol-Version"] = version
    request = urllib.request.Request(client.root + "mcp", data=line, headers=headers)
    try:
        response = client.http.open(request, timeout=105)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        if response.status in (429, 502, 503, 504):
            raise ConnectionError("服务暂时繁忙")
        if response.status == 202:
            return None
        if response.headers.get_content_type() != "application/json":
            raise ValueError("服务未返回 MCP 响应")
        data = response.read(MAX_RESPONSE + 1)
        if len(data) > MAX_RESPONSE:
            raise ValueError("响应过大，请按页核对")
        return json.loads(data)


def request(client, msg, raw, version):
    """短时换版或断链时只重试同一条已知只读请求，写入与未知工具绝不自动重发。"""
    params = msg.get("params")
    safe = msg["method"] in ("initialize", "ping", "tools/list") or (
        msg["method"] == "tools/call"
        and isinstance(params, dict)
        and params.get("name") in READ_TOOLS
    )
    started = time.monotonic()
    for i in range(4):
        can_retry = safe and i < 3 and time.monotonic() - started < 30
        try:
            response = exchange(client, raw, version)
        except (OSError, http.client.HTTPException):
            if not can_retry:
                raise
        else:
            result = response.get("result", {}) if isinstance(response, dict) else {}
            if not (
                can_retry
                and isinstance(result, dict)
                and result.get("isError")
                and (result.get("structuredContent") or {}).get("nextAction")
                == "retrySameArguments"
            ):
                return response
        time.sleep(3 * (2**i))


def relay(client, raw, state):
    try:
        msg = json.loads(raw)
    except (ValueError, RecursionError):
        return failure(None, "请求格式无效", -32700)
    if (
        not isinstance(msg, dict)
        or msg.get("jsonrpc") != "2.0"
        or not isinstance(msg.get("method"), str)
    ):
        return failure(None, "请使用一条 MCP 请求", -32600)
    ident = msg.get("id")
    # 通知不需要响应。禁止将无编号的 tools/call 转成实际调用。
    if "id" not in msg and not msg["method"].startswith("notifications/"):
        return None
    try:
        reply = request(client, msg, raw, state.get("version"))
        if "id" not in msg:
            return None
        if (
            not isinstance(reply, dict)
            or reply.get("jsonrpc") != "2.0"
            or reply.get("id") not in (ident, None)
        ):
            raise ValueError("响应编号不一致")
        if "error" in reply:
            reply["id"] = ident
        elif reply.get("id") != ident or "result" not in reply:
            raise ValueError("响应内容无效")
        elif msg["method"] == "initialize":
            state["version"] = reply["result"]["protocolVersion"]
        return reply
    except (
        OSError,
        http.client.HTTPException,
        KeyError,
        TypeError,
        ValueError,
        RecursionError,
    ):
        # 通信异常后，接入方用原 requestId 查回执。此处绝不盲重发写入。
        if "id" in msg:
            return failure(
                ident,
                "MCP 通信异常，请检查地址和授权。保存中断后先查 read_save_receipt。",
            )


def check(client):
    """不读取单据正文或附件，只报告协议、工具数量、授权模式及范围。"""
    state = {}

    def rpc(ident, method, params):
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        if ident is not None:
            payload["id"] = ident
        reply = relay(client, json.dumps(payload).encode(), state)
        if ident is None:
            return
        if reply.get("error"):
            raise SystemExit(reply["error"]["message"])
        return reply["result"]

    rpc(
        1,
        "initialize",
        {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "jxc-check", "version": "1"},
        },
    )
    rpc(None, "notifications/initialized", {})
    tools = {v["name"] for v in rpc(2, "tools/list", {})["tools"]}
    status = rpc(3, "tools/call", {"name": "typeset_status", "arguments": {}})
    if status.get("isError"):
        raise SystemExit("无法读取制作身份，请检查授权")
    grant = status["structuredContent"]
    if ("save_layout" in tools) != grant["writable"]:
        raise SystemExit("工具清单与授予的能力不一致，请停止操作")
    print(
        json.dumps(
            {
                "protocol": state["version"],
                "toolCount": len(tools),
                "canSave": grant["writable"],
                "mode": grant["capability"],
                "blind": grant.get("blind", False),
                "extendedInputs": grant.get("extendedInputs", False),
                "jobs": grant["granted"],
                "expiresAt": grant["expiresAt"],
            },
            ensure_ascii=False,
        )
    )


def stdio_response(reply):
    """兼容优先读取结构化字段而省略图片块的客户端。"""
    result = reply.get("result") if isinstance(reply, dict) else None
    if not isinstance(result, dict) or "structuredContent" not in result:
        return reply
    blocks = result.get("content") or []
    if not any(isinstance(b, dict) and b.get("type") == "image" for b in blocks):
        return reply
    # 图片工具的第一块已含完整元数据。只移除重复副本，保留图片、次序及纯文本工具的原契约。
    if not isinstance(blocks[0], dict) or blocks[0].get("type") != "text":
        return reply
    try:
        if json.loads(blocks[0]["text"]) != result["structuredContent"]:
            return reply
    except (KeyError, TypeError, ValueError, RecursionError):
        return reply
    return {**reply, "result": {k: v for k, v in result.items() if k != "structuredContent"}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--site", default=os.environ.get("JXC_SITE"), required=not os.environ.get("JXC_SITE")
    )
    parser.add_argument("--key", required=True, help="本地排版凭证文件路径")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument(
        "--config", action="store_true", help="只输出不含凭证的本机 stdio 客户端配置"
    )
    actions.add_argument(
        "--check",
        action="store_true",
        help="只检查远程服务连接和权限，不读原件、不写入",
    )
    options = parser.parse_args()
    client = Client(options.key, options.site)
    if options.check:
        return check(client)
    if options.config:
        config = {
            "command": sys.executable,
            "args": [
                str(Path(__file__).resolve()),
                "--site",
                options.site,
                "--key",
                str(Path(options.key).resolve()),
            ],
        }
        print(
            json.dumps(
                {"mcpServers": {"jinxiaocheng": config}}, ensure_ascii=False, indent=2
            )
        )
        return
    state = {}
    while raw := sys.stdin.buffer.readline(MAX_REQUEST + 2):
        if len(raw.rstrip(b"\r\n")) > MAX_REQUEST:
            while raw and not raw.endswith(b"\n"):
                raw = sys.stdin.buffer.readline(65536)
            reply = failure(None, "请求超过 4 MB", -32600)
        else:
            reply = relay(client, raw.rstrip(b"\r\n"), state)
        if reply is not None:
            data = json.dumps(
                stdio_response(reply), ensure_ascii=False, allow_nan=False, separators=(",", ":")
            )
            sys.stdout.buffer.write(data.encode() + b"\n")
            sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
