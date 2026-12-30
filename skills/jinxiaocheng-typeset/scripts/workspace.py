"""锦小橙外部排版工作目录。Python 3.11+，只通过授权接口处理一单。"""

import argparse
import hashlib
import html
import json
import os
import re
import secrets
import sys
from html.parser import HTMLParser
from pathlib import Path

from jxc import Client, Error


def require(test, message):
    if not test:
        raise ValueError(message)


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def put(path, value, *, first=False):
    """先落同目录临时文件。请求在发出前独占写入，断线可原样重试。"""
    target = (
        path if first else path.with_name("." + path.name + "." + secrets.token_hex(8))
    )
    with os.fdopen(
        os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
        "w",
        encoding="utf-8",
    ) as f:
        f.write(
            value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, indent=2)
        )
        f.flush()
        os.fsync(f.fileno())
    if not first:
        target.replace(path)


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def bind(canvas):
    return {k: canvas[k] for k in ("revision", "nativeStamp", "ticketRevision")}


def proof(pic):
    """离线核图，仅加载本接口带回的图片。页面不夹带访问凭证。"""
    markup = pic["html"]
    for src, data in sorted(pic.get("media", {}).items(), key=lambda x: -len(x[0])):
        if src and re.match(r"data:image/(?:png|jpeg|gif|webp);base64,", data):
            markup = markup.replace(html.escape(src, quote=False), data).replace(
                src, data
            )
    title = html.escape(pic["title"])
    policy = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; object-src 'none'"
    cover = pic.get("cover") or {}
    covers = "".join(
        '<img alt="' + label + '" src="' + html.escape(cover[name], quote=True) + '">'
        for name, label in (("wide", "头条"), ("square", "方图"))
        if name in cover
    )
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{policy}"><meta name="referrer" content="no-referrer">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>
<style>body{{margin:auto;max-width:375px;padding:18px 16px;font:16px/1.7 system-ui;color:#1e2a38;overflow-wrap:anywhere}}img{{max-width:100%}}h1{{font-size:22px;line-height:1.4}}small{{color:#6f7988}}aside{{margin-top:34px;border-top:1px solid #ddd}}</style>
<body><small>工作台校样 · {str(pic["digest"])[:12]}</small><h1>{title}</h1>{markup}""" + (
        "<aside><h3>封面取景 · 正文以外</h3>" + covers + "</aside>" if covers else ""
    )


class Structure(HTMLParser):
    """正式导出可能重排样式属性。仍需核对每个节点的属性、文本及图位，不只比较字数。"""

    def __init__(self):
        super().__init__()
        self.items = []

    def handle_starttag(self, tag, attrs):
        def canonical(key, value):
            if key != "style" or value is None:
                return value
            return sorted(v.strip() for v in value.split(";") if v.strip())

        self.items.append(
            (tag, sorted([(k, canonical(k, v)) for k, v in attrs], key=lambda x: x[0]))
        )

    def handle_endtag(self, tag):
        self.items.append(("/", tag))

    def handle_data(self, data):
        self.items.append(("text", data))


def shape(pic):
    dom = Structure()
    dom.feed(pic["html"])
    dom.close()
    return fingerprint(dom.items)


def base_plan(job, source, data):
    """这是原件清点稿。版式、图位和准确标题由排版员按工单确认。"""
    blocks = []
    for unit in data["units"]:
        kind = unit["kind"]
        blocks.append(
            {"kind": "body" if kind == "text" else kind, "number": unit["number"]}
        )
    return {
        "mode": "compose",
        "title": job["postTitle"],
        "source": source,
        "blocks": blocks,
        "templateId": "plain",
        "frames": "off",
    }


def start(client, args):
    code = args.code
    require(code, "请提供 --code XQ-需求编号或完整 ticketId")
    matches = [
        r
        for r in client.jobs()
        if r["code"] == code.upper() or r["ticketId"] == code.lower()
    ]
    require(
        len(matches) == 1, "工单不唯一或不在范围内，请查 list，必要时用完整 ticketId"
    )
    row = matches[0]
    endpoint = "jobs/" + row["ticketId"]
    current = client.call(endpoint + "/canvas")
    ticket = client.call(endpoint)
    require(
        ticket["ticketRevision"] == current["ticketRevision"], "工单已变化，请重新读取"
    )
    folder = args.dir
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    put(folder / "request.json", ticket)
    put(folder / "canvas.json", current)
    put(folder / "styles.json", client.call(endpoint + "/styles"))
    context = {
        "root": client.root,
        "client": client.call("me")["id"],
        "job": row["ticketId"],
        "target": current["id"],
        "scope": current["capability"],
        "account": row["accountId"],
        "bound": bind(current),
    }
    put(folder / "context.json", context)
    words = [a for a in ticket["attachments"] if a["type"] == "word"]
    source = (
        load(args.source)
        if args.source
        else {"word": words[0]["id"]}
        if len(words) == 1
        else None
    )
    plan = None
    if source:
        data = client.call(endpoint + "/parse", source)
        put(folder / "source.json", data)
        if not current["exists"]:
            plan = base_plan(ticket, source, data)
    if current["exists"]:
        plan = {"mode": "patch", "replace": []}
    if plan:
        put(folder / "plan.json", {**plan, **bind(current)})
    return {
        "scope": context["scope"],
        "ticket": ticket["code"],
        "account": row["accountName"],
        "wordCount": len(words),
        "canvas": current["exists"],
        "next": "核对需求及原件并编辑 plan.json"
        if plan
        else "原件不唯一或没有 Word，请按接口文档手工选择来稿和创建 plan.json",
    }


def in_scope(client, folder):
    ctx = load(folder / "context.json")
    require(
        client.root == ctx["root"] and client.call("me")["id"] == ctx["client"],
        "当前站点或应用与工作目录不匹配",
    )
    return ctx, "jobs/" + ctx["job"]


def trial(client, args):
    folder = args.dir
    ctx, endpoint = in_scope(client, folder)
    plan = load(folder / "plan.json")
    require(
        not (folder / "operation.json").exists(),
        "本轮已有保存请求，请先复查原回执。下一轮另开目录",
    )
    require(bind(plan) == ctx["bound"], "不能手改版本。请以新目录取最新画布")
    if plan.get("source"):
        put(folder / "source.json", client.call(endpoint + "/parse", plan["source"]))
    query = {"plan": plan, "includeMedia": True}
    if ctx["scope"] == "replay":
        query["roundTrip"] = True
    pic = client.call(endpoint + "/preview", query)
    require(pic["capability"] == ctx["scope"] and not pic["saved"], "试排范围不匹配")
    if ctx["scope"] == "replay":
        require(pic.get("roundTrip", {}).get("verified"), "隔离重开没有通过")
    put(folder / "preview.json", pic)
    put(folder / "proof.html", proof(pic))
    review = {
        "job": ctx["job"],
        "plan": fingerprint(plan),
        "preview": fingerprint(pic),
        "checks": pic["checks"],
        "missingMedia": len(pic["unavailableMedia"]),
        "parts": len(pic["parts"]),
        "images": len(pic["images"]),
        "tables": pic["tables"],
    }
    review["reviewId"] = fingerprint(review)
    put(folder / "review.json", review)
    return review


def save(client, args):
    folder = args.dir
    ctx, endpoint = in_scope(client, folder)
    require(ctx["scope"] in ("copy", "edit"), "回放凭证只能试排")
    require(
        args.target and args.target == ctx["target"],
        "请确认工作目录中指定的 --target 稿件编号",
    )
    report = load(folder / "review.json")
    plan = load(folder / "plan.json")
    pic = load(folder / "preview.json")
    expected = report.pop("reviewId")
    require(
        expected == args.reviewed == fingerprint(report)
        and report["job"] == ctx["job"],
        "请先人工核对本次预览并提供 --reviewed",
    )
    require(
        fingerprint(plan) == report["plan"] and fingerprint(pic) == report["preview"],
        "方案或预览已变，请重新试排",
    )
    require(not pic.get("unavailableMedia"), "尚有无法查看的图片，请重新核对")
    checks = pic["checks"]
    op = folder / "operation.json"
    if op.exists():
        data = load(op)
        require(
            data["plan"] == plan
            and data["previewId"] == pic["previewId"]
            and data["acknowledge"] == checks,
            "上次请求与本次方案不一致，请先回读画布",
        )
    else:
        # 只有明确核对过差异才能提交原样检查报告。客户端不替制作人自动判断是否可交付。
        if checks["changedParagraphs"] or checks["missingImages"]:
            require(
                args.note and args.note.strip(),
                "请说明变更段落和未用图片的原因，例如客户要求删除末图",
            )
        current = client.call(endpoint + "/canvas")
        require(
            current["id"] == args.target and bind(current) == ctx["bound"],
            "目标稿、需求或画布已变，请另开目录",
        )
        data = {
            "requestId": secrets.token_hex(16),
            "plan": plan,
            "previewId": pic["previewId"],
            "acknowledge": checks,
        }
        put(
            folder / "review-note.json",
            {"reviewId": expected, "note": args.note or ""},
            first=True,
        )
        put(op, data, first=True)
    result = client.call(endpoint + "/save", data)
    require(
        result["id"] == ctx["target"]
        and result["digest"] == pic["digest"]
        and result["ticketId"] == ctx["job"],
        "回执与试排不匹配，请停止并回读",
    )
    put(folder / "receipt.json", result)
    return verify(client, args)


def verify(client, args):
    folder = args.dir
    ctx, endpoint = in_scope(client, folder)
    require(
        ctx["scope"] != "replay",
        "隔离回放使用 preview.json 中的 roundTrip，不生成线上稿件",
    )
    current = client.call(endpoint + "/canvas")
    require(current["exists"] and current["id"] == ctx["target"], "没有可回读的画布")
    pic = client.call(endpoint + "/render", {"includeMedia": True})
    put(folder / "reopened.json", pic)
    put(folder / "reopened.html", proof(pic))
    require(
        pic["rerendered"]
        and bind(pic) == bind(current)
        and pic["id"] == ctx["target"]
        and pic["accountId"] == ctx["account"],
        "读取期间目标已变，请重新核对",
    )
    require(not pic["unavailableMedia"], "部分图片未能回读，先检查媒体及权限")
    for field in ("title", "templateId", "text", "tables", "images", "cover"):
        require(pic.get(field) == current.get(field), f"画布重开后 {field} 不一致")
    require(
        shape(pic) == shape(current), "重开后的排版结构或样式发生变化，请核对两份预览"
    )
    if (folder / "receipt.json").exists():
        receipt = load(folder / "receipt.json")
        expected = load(folder / "preview.json")
        require(
            receipt["digest"] == current["digest"] == expected["digest"]
            and receipt["nativeStamp"] == current["nativeStamp"]
            and receipt["revision"] == current["revision"],
            "回读版本不同于保存回执，请先查是否有新改动",
        )
        require(expected["media"] == pic["media"], "图片回读不一致，请核图")
    return {
        "id": current["id"],
        "revision": current["revision"],
        "editor": current["editor"],
        "preview": current["preview"],
        "images": len(pic["images"]),
        "parts": len(pic["parts"]),
        "tables": pic["tables"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("open", "trial", "save", "verify"))
    parser.add_argument("--dir", type=Path, required=True)
    parser.add_argument("--code")
    parser.add_argument("--key", default="client.key")
    parser.add_argument("--site", default=os.environ.get("JXC_SITE"))
    parser.add_argument("--source", type=Path, help="原件选择 JSON，open 时可用")
    parser.add_argument("--target")
    parser.add_argument("--reviewed")
    parser.add_argument("--note")
    args = parser.parse_args()
    if not args.site:
        parser.error("请指定工作台 HTTPS 根地址")
    try:
        client = Client(args.key, args.site)
        result = {"open": start, "trial": trial, "save": save, "verify": verify}[
            args.action
        ](client, args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (Error, ValueError, OSError, KeyError) as e:
        print(str(e), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
