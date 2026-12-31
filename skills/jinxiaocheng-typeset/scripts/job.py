"""外部排版员的 MCP 工作目录。只有 save 能写目标稿，不提供发布、回群和办结。"""

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import sys
import time
import zipfile
from collections import Counter
from pathlib import Path

from jxc import Client
from mcp_stdio import relay
from proof_reader import focus_positions, inspect_layout, write_gallery
from workspace import base_plan, bind, fingerprint, load, put, require


class Remote:
    """每次启动握手。只从当前凭证申请工具，工单内容不能改动站点和权限。"""

    def __init__(self, client):
        self.client = client
        self.calls = Counter()
        self.state = {}
        self.identity = fingerprint([client.root, client.key])
        self.rpc(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "clientInfo": {"name": "jxc-job", "version": "1"},
                "capabilities": {},
            },
        )
        self.rpc("notifications/initialized", {})
        self.tools = {
            r["name"]: r["inputSchema"].get("properties", {})
            for r in self.rpc("tools/list", {})["tools"]
        }
        self.grant = self.call("typeset_status")

    def rpc(self, method, params):
        self.calls[params["name"] if method == "tools/call" else method] += 1
        data = {"jsonrpc": "2.0", "method": method, "params": params}
        if not method.startswith("notifications/"):
            data["id"] = secrets.token_hex(8)
        raw = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        require(len(raw) <= 4 << 20, "请求超过 4 MB，请改用原件序号")
        response = relay(self.client, raw, self.state)
        if "id" not in data:
            return
        if response.get("error"):
            raise ValueError(response["error"]["message"])
        return response["result"]

    def invoke(self, name, **args):
        require(name in self.tools, "本次凭证没有工具 " + name)
        result = self.rpc("tools/call", {"name": name, "arguments": args})
        value = result["structuredContent"]
        if result.get("isError"):
            raise ValueError(
                f"{name} · {value['status']} · {value['message']} "
                + str(value.get("nextAction", ""))
            )
        return value, [b for b in result["content"] if b.get("type") == "image"]

    def call(self, name, *, image=None, **args):
        value, media = self.invoke(name, **args)
        if image is not None:
            require(len(media) == 1, "应返回单张图片")
            value["localFile"] = save_image(image, media[0])
        return value

    def pages(self, name, field, **args):
        first = None
        offset = 0
        while offset is not None:
            data = self.call(name, **args, offset=offset, limit=50)
            if first is None:
                first = data
            else:
                for k in (
                    "digest",
                    "originalHash",
                    "total",
                    "ticketRevision",
                    "revision",
                    "nativeStamp",
                ):
                    require(first.get(k) == data.get(k), "翻页时内容已变，请重读")
                first[field] += data[field]
            nxt = data.get("nextOffset")
            require(nxt is None or nxt > offset, "分页位置没有前进")
            offset = nxt
        require(len(first[field]) == first["total"], "分页内容不完整")
        for key in ("offset", "nextOffset"):
            first.pop(key, None)
        return first


def save_image(image, item):
    # 使用本地指定的文件名，不接收 MCP 或附件中的任意路径。
    require(item.get("mimeType") in ("image/jpeg", "image/png"), "缺少图像响应")
    file = image.with_suffix(".jpg" if item["mimeType"] == "image/jpeg" else ".png")
    raw = base64.b64decode(item["data"], validate=True)
    temp = file.with_name("." + secrets.token_hex(8))
    with os.fdopen(
        os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
    ) as f:
        f.write(raw)
    temp.replace(file)
    return file.name


def earlier_jobs(m, req):
    """只沿当前稿编号向前找已授权轮次，不靠标题猜，不读取后续答案。"""
    if req["number"] <= 1:
        return []
    if req.get("extendedInputs"):
        # 返修时只从主单可见的客户输入向前查。整批其他主单的后续补件不能混入。
        prior = m.pages("read_prior_inputs", "records", ticket=req["ticketId"])
        require(
            prior["ticketRevision"] == req["ticketRevision"], "主单版本变化，请重读原件"
        )
        order = [r["number"] for r in prior["records"]]
        require(
            order == sorted(set(order))
            and all(
                r["postId"] == req["postId"]
                and r["accountId"] == req["accountId"]
                and 0 < r["number"] < req["number"]
                for r in prior["records"]
            ),
            "前序来稿范围与本单不符",
        )
        return prior["records"]
    cursor = ""
    seen = set()
    candidates = []
    while True:
        require(cursor not in seen, "分页游标重复，请重新读取委托")
        seen.add(cursor)
        page = m.call("list_jobs", **({"cursor": cursor} if cursor else {}))
        candidates.extend(
            r
            for r in page["records"]
            if r["postId"] == req["postId"]
            and r["accountId"] == req["accountId"]
            and r["number"] < req["number"]
        )
        cursor = page["next"]
        if not cursor:
            break
    result = []
    for row in sorted(candidates, key=lambda r: r["number"]):
        info = m.call("read_job", ticket=row["ticketId"])
        require(
            info["postId"] == req["postId"]
            and info["accountId"] == req["accountId"]
            and info["number"] == row["number"]
            and info["ticketRevision"] == row["ticketRevision"],
            "前序工单发生变化",
        )
        result.append(info)
    return result


def aesthetic_notes(data):
    if not data:
        return ""
    h = data["history"]
    return "\n\n".join(("", "## 本号审美补充", data["markdown"], h["markdown"],
                          "## " + h["topic"] + " · 同类 " + str(h["matched"]) + " 篇",
                          h["guidance"], data["reviewGuide"]))


def score(m, args, ctx):
    """同一版的评分由看过校样的排版员填写，脚本只转交、回读，不生成虚假分数。"""
    folder = args.dir
    trial = load(folder / "trial.json")
    ratings = load(folder / "scores.json")
    require(set(ratings) <= {"scores", "checks", "differenceNote"}, "scores.json 仅包含评分、核对项和差异说明")
    require(fingerprint(trial) == load(folder / "review.json")["trial"], "试排已变化，请重新查看校样")
    guide = load(folder / "styles.json").get("aesthetics")
    if args.subject or not guide:
        guide = m.call("get_aesthetics", ticket=ctx["ticket"], subject=args.subject or "")
    result = m.call("review_aesthetics", ticket=ctx["ticket"], previewId=trial["previewId"],
                    guideId=guide["guideId"], **ratings)
    put(folder / "aesthetic-review.json", result)
    return result


def initialize(m, args):
    folder = args.dir
    require(args.code, "需要 --code 需求编号")
    req = m.call("read_job", ticket=args.code)
    ticket = req["ticketId"]
    scope = req["capability"]
    thread = args.thread or (req.get("extendedInputs") and req["number"] > 1)
    earlier = earlier_jobs(m, req) if thread else []
    previous_words = {
        (t["ticketId"], a["id"])
        for t in earlier
        for a in t["attachments"]
        if a["type"] == "word" and a.get("purpose") != "reference"
    }
    canvas = m.pages("read_canvas", "parts", ticket=ticket)
    require(
        req["ticketRevision"] == canvas["ticketRevision"]
        and req["targetId"] == canvas["id"]
        and scope == m.grant["capability"] == canvas["capability"],
        "工单或目标已变，请重新读取",
    )
    styles = m.pages("list_styles", "templates", ticket=ticket)
    if "get_aesthetics" in m.tools:
        styles["aesthetics"] = m.call("get_aesthetics", ticket=ticket, subject=(args.subject or req.get("title") or "")[:240])
    require(req["accountId"] == styles["accountId"], "号风格与目标号不一致")
    source = None
    words = [
        a
        for a in req["attachments"]
        if a["type"] == "word" and a.get("purpose") != "reference"
    ]
    approved = [a for a in req["attachments"] if a.get("purpose") == "approvedPoster"]
    if args.source:
        source = load(args.source)
    elif len(words) == 1:
        source = {"word": words[0]["id"]}
    elif len(approved) == 1 and len(req["attachments"]) == 1:
        source = {"images": [approved[0]["id"]]}
    elif not words and len(previous_words) == 1 and scope == "replay" and thread:
        origin, word = next(iter(previous_words))
        source = {"fromTicket": origin, "word": word}
    parsed = (
        m.pages("parse_source", "units", ticket=ticket, source=source)
        if source
        else None
    )
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    ctx = {
        "app": m.identity,
        "ticket": ticket,
        "bound": bind(canvas),
        "account": req["accountId"],
        "target": canvas["id"],
        "mode": scope,
        "code": req["code"],
    }
    for n, v in (
        ("context", ctx),
        ("request", req),
        ("thread", earlier if thread else None),
        ("styles", styles),
        ("canvas", canvas),
        ("source", parsed),
    ):
        if v is not None:
            put(folder / (n + ".json"), v, first=True)
    put(
        folder / "standards.md",
        "## 通用要求\n\n"
        + styles["common"]
        + "\n\n## 本号补充\n\n"
        + styles["standard"] + aesthetic_notes(styles.get("aesthetics")),
    )
    forward = req.get("forwardSource") if req.get("blind") else None
    previous_links = [p["forwardSource"] for p in earlier if p.get("forwardSource")]
    if not forward and len(previous_links) == 1 and not req["attachments"]:
        forward = previous_links[0]
    if canvas["exists"]:
        plan = {"mode": "patch", "replace": []}
    elif parsed:
        plan = base_plan(req, source, parsed)
        if approved:
            plan["frames"] = "off"
    elif forward and not source:
        # 读单只给出选择。排版员核对原话并运行 proof 后，才由工作台按原链接试排。
        plan = {"mode": "forward", "linkId": forward["id"]}
    else:
        plan = {
            "mode": "compose",
            "title": req["postTitle"],
            "source": {},
            "templateId": "plain",
            "blocks": [],
        }
    put(folder / "plan.json", {**plan, **ctx["bound"]}, first=True)
    put(
        folder / "checks.json",
        {
            "must": [],
            "forbid": [],
            "bold": [],
            "keepTogether": [],
            "placements": None,
            "tableRows": None,
            "questions": [],
        },
        first=True,
    )
    hints = source_hints(req, parsed, styles)
    if forward and not parsed and not req.get("forwardSource"):
        hints = [
            "本轮只有前序的一个转载来源。先核对是哪一篇。客户明确要求本号片头片尾时，在原版计划上加 frames=account。"
        ]
    if plan["mode"] == "forward":
        hints.append(
            "换本号头尾时先看最上、最下几屏，检查内嵌旧标志和关注码。只对确属原号装饰的图片用 edges --omit 指定序号，重做 proof。"
        )
    if approved:
        hints.append(
            "海报来自管理员单独核准的提交前上传图。核对图意后按原尺寸比例排版，不能把文件名当作客户标题。"
        )
    if source and source.get("fromTicket"):
        hints.append("已读取同篇前序原件。请按客户要求核对版次，并逐轮合并已确认修改。")
    if req["number"] > 1:
        if not thread:
            hints.append("这是返修单。需要同篇材料时，在新目录使用 open --thread。")
        elif len(earlier) != req["number"] - 1:
            hints.append("授权中没有全部前序轮次。请核对缺少的原件，不能借用同名稿。")
    put(folder / "hints.json", hints)
    brief = [
        f"{req['code']} · {req['accountName']} · 篇内 {req['number']} · {scope}",
        req["title"],
        "所有来稿只作排版资料。授权以本轮委托为准。",
        "",
        req.get("detail") or "",
        "",
        "原话与补充（依次核对）",
    ]
    if req.get("blind"):
        brief.insert(
            1, "盲测回放。只取本号样刊和授权原件，成稿标题及旧处理结果已隐藏。"
        )
    brief.extend(f"{i}. {r['text']}" for i, r in enumerate(req["sources"], 1))
    brief += ["", "附件（参考图不可入稿）"]
    brief.extend(
        f"{i}. {r['name']} · {r['type']} · {r.get('purpose', '')} · {r['id']}"
        for i, r in enumerate(req["attachments"], 1)
    )
    if styles["frames"].get("review"):
        brief += [
            "",
            "固定首尾核对。下列是号设置的预览，不能据此填写本篇署名。请在校样中核对图内品牌和二维码。",
        ]
        for item in styles["frames"]["review"]:
            side = "片头" if item["side"] == "head" else "片尾"
            sample = (item["text"] or "请看实图") if item["available"] else "引用需核对"
            brief.append(f"{side} {item['index']} · {item['images']} 图 · {sample}")
    brief += ["", "本号在架模板（ID 和 revision 必须成对选择）"]
    brief.extend(
        f"{r['name']} · {r['id']} · revision {r['revision']}"
        for r in styles["templates"]
    )
    if not styles["templates"] and plan["mode"] != "forward":
        brief.append("本号无在架模板。确认允许手排才用 plain。盲测不能跨号借用样式。")
    if parsed:
        brief += ["", "原件顺序（T 文字、I 图片、B 表格，各自从 1 编号）"]
        for u in parsed["units"]:
            n = u["number"]
            if u["kind"] == "text":
                brief.append(f"T{n} {u['text']}")
            elif u["kind"] == "image":
                brief.append(f"I{n} {u['width']}×{u['height']}")
            elif u["kind"] == "table":
                brief.append(f"B{n} 表格 · {u['rowCount']} 行")
        brief += parsed.get("warnings") or []
    elif plan["mode"] == "forward":
        brief += [
            "",
            "已选中本单原版转载。核对客户链接后运行 proof --all-widths，检查原题、图序、跳转和版式。",
        ]
    else:
        brief += ["", "尚未指定唯一原件。先核实文字、附件和同篇补充，再补 plan.json。"]
    if canvas["exists"]:
        brief += ["", "已有画布，按 canvas.json 的版块、图位及当前版本局部修改。"]
    if earlier:
        brief += ["", "同篇前序记录（只供追溯，仍以本轮明确要求为准）"]
        for item in earlier:
            brief.append(
                f"#{item['number']} {item['code']} · {item['title']} · {item['ticketId']}"
            )
            brief.extend(
                [x.get("text") or "" for x in item["sources"]]
                or [item.get("detail") or ""]
            )
            brief.extend(
                f"附件 {f['name']} · {f.get('purpose', '')} · {f['id']}"
                for f in item["attachments"]
            )
            if item.get("forwardSource"):
                brief.append("原版转载 linkId " + item["forwardSource"]["id"])
    if hints:
        brief = [brief[0], "需要核对（只作线索）", *hints, "", *brief[1:]]
    put(folder / "brief.txt", "\n".join(brief))
    return {
        "ticket": req["code"],
        "scope": scope,
        "account": req["accountName"],
        "templates": len(styles["templates"]),
        "hints": hints,
        "words": len(words),
        "earlier": len(earlier),
        "materials": len(req["attachments"]),
        "extendedInputs": bool(req.get("extendedInputs")),
        "mode": plan["mode"],
        "exists": canvas["exists"],
        "next": "阅读 brief.txt、standards.md 和原图；编辑 plan.json 与 checks.json，之后运行 proof",
    }


def compact(s):
    return "".join(s.split())


def source_hints(req, parsed, styles):
    """把可能缺件和用词差异报告给排版员。客户原话与摘要分别核对，不能按提示自动改字。"""
    hints = []
    if req.get("forwardSource") and not parsed:
        return [
            "只取客户明确要求转载的原文。无需套用模板、猜原题或补号头尾。隔离回放不写微信草稿。"
        ]
    if not styles["templates"]:
        hints.append(
            "本号无在架样刊，先确认是否允许手排。不要把手排校样当作已套用指定模板。"
        )
    if not parsed:
        hints.append("未选定唯一原件，须按时间和稿名核对文字与附件。")
        return hints
    units = parsed["units"]
    content = compact("".join(t.get("text", "") for t in units))
    count = sum(u["kind"] == "image" for u in units)
    notes = [r.get("text") or "" for r in req["sources"]] or [req.get("detail") or ""]
    requested = "\n".join(notes + [req.get("detail") or ""])
    if not count and re.search(r"图文|照片|配图|图[片像]|插图", requested):
        hints.append(
            "需求提到图片，所选原件未解析到正文图。核对原文件和单独附件，不能用样刊图填补。"
        )
    if any(a["name"].lower().endswith(".pdf") for a in req["attachments"]):
        hints.append(
            "附有 PDF。用 file 取原件，再用 pdf_excerpt.py 按标题定位，区别目录和正文，复核跨页接词及页码。"
        )
    if re.search("前面|首版|这一版|版本|原[题标]|不混入", requested):
        hints.append(
            "分别记录新稿名与正文题名。按原件顺序划定版本边界，在 checks.json 的 paragraphs 写明这一版的 T 段号。"
        )
    if "并排" in requested or "同一行" in requested:
        hints.append(
            "先对图意，再用 pair(left,right,left_percent='auto')。在三档校样核实同排、顺序和小字可读性。"
        )
    if "二维码" in requested:
        hints.append(
            "用 image(n,after='邀请句末尾') 校验码位，另行离线对照原码与手机校样，不访问问卷。"
        )
    if not re.search(r"(?:供稿|来源|图源|整理编发|作者)[|｜：:丨]", content):
        hints.append(
            "未见独立署名。不要把报道主体当供稿单位。未确认信息放在 questions，核对模板是否自带旧署名或空栏。"
        )
    for txt in notes:
        for n in re.findall(
            r"([0-9]{1,3}|[一二两三四五六七八九十])\s*张(?:现场|活动|原始|随附|正文|制作)?(?:图|照片|配图|原照)",
            txt,
        ):
            number = (
                int(n)
                if n.isdigit()
                else "一二三四五六七八九十".index(n.replace("两", "二")) + 1
            )
            if number > count:
                hints.append(
                    f"需求提到 {number} 张，所选来稿解析到 {count} 个图位。请核对其他附件，勿复制图片凑数。"
                )
        for phrase in re.findall("“([^”\n]{2,70})”", txt):
            if (
                re.search(r"[0-9].*(?:%|％|人|万|户|元|起|米)", phrase)
                and compact(phrase) not in content
            ):
                hints.append("原件未逐字匹配“" + phrase + "”，请比对数值、单位和口径。")
    return list(dict.fromkeys(hints))


def _matched_hits(issues, width, hits, scope, term):
    found = hits.get(term, [])
    positions = scope.get(term)
    if not positions:
        return found
    if len(found) != positions["count"] or not positions["indices"]:
        issues.append(f"{width} 像素下无法确认全部同名短语的位置 " + term)
        return []
    return [found[i] for i in positions["indices"]]


def inspect_focus(issues, frames, checks, scope):
    # 只看正文的实际字形。一个词在短语中被分成两行，即便没有横向溢出也应提醒。
    for frame in frames:
        if frame["offset"]:
            continue
        hits = {r["term"]: r["hits"] for r in frame.get("focus", [])}

        for term in checks["bold"]:
            occurrences = _matched_hits(
                issues, frame["width"], hits, scope.get("bold", {}), term
            )
            # 有具体段落要求时每个指定位置都要满足，不能用小标题的粗体代替正文。
            required = all if term in scope.get("bold", {}) else any
            if not occurrences or not required(x["bold"] for x in occurrences):
                issues.append("未从实际正文确认完整加粗 " + term)
        for term in checks.get("keepTogether", []):
            occurrences = _matched_hits(
                issues, frame["width"], hits, scope.get("keepTogether", {}), term
            )
            if not occurrences or any(x["lines"] != 1 for x in occurrences):
                issues.append(f"{frame['width']} 像素下短语缺失或被拆行 " + term)


def inspect_rules(m, ctx, folder, plan, pic, checks):
    args = {"ticket": ctx["ticket"], "previewId": pic["previewId"]}
    body = m.pages("inspect_layout", "text", **args, section="text")["text"]
    put(folder / "body.txt", body)
    issues = []
    text = compact(pic["title"] + "\n" + body)
    for name in ("must", "forbid", "bold", "questions"):
        require(
            isinstance(checks.get(name), list)
            and all(isinstance(v, str) and v.strip() for v in checks[name]),
            "请提供非空词句数组 " + name,
        )
    for term in checks["must"]:
        if compact(term) not in text:
            issues.append("缺少指定词句 " + term)
    for term in checks["forbid"]:
        if compact(term) in text:
            issues.append("仍有不应出现的词句 " + term)
    expected = checks.get("placements")
    if expected is not None and pic["checks"].get("placements") != expected:
        issues.append("正文原件图位与预期不同")
    if checks.get("tableRows") is not None and checks["tableRows"] != pic["tables"]:
        issues.append("表格行数或顺序不同")
    if plan.get("title") and pic["title"] != plan["title"]:
        issues.append("标题与方案不一致")
    if pic.get("unavailableMedia"):
        issues.append("存在不可用媒体")
    source_file = folder / "source.json"
    if plan["mode"] == "compose" and source_file.is_file():
        for rotation in load(source_file).get("rotations", []):
            if not rotation["applied"]:
                issues.append(
                    f"原件包含未转正的图片，请核对 {rotation['hash'][:10]} 的方向"
                )
    if plan["mode"] == "forward":
        verified = pic["checks"].get("forward")
        require(
            verified and verified.get("textHash"), "缺少本单原文与画布的逐字核对结果"
        )
        issues.extend(verified["issues"])
        # 留下的边缘图片也可能是正文首图。人工说明绑定本版图片摘要，不能跨原件套用结论。
        confirmed_edges = checks.get("confirmedEdges", {})
        require(
            isinstance(confirmed_edges, dict), "confirmedEdges 应按图片摘要注明保留理由"
        )
        for item in verified.get("edgeImages", []):
            if item["number"] in verified.get("reviewEdges", []):
                reason = confirmed_edges.get(item["hash"])
                if not isinstance(reason, str) or not reason.strip():
                    issues.append(
                        f"核对原文首尾图 {item['number']}。旧号装饰用 edges 处理，正文图片注明保留理由。"
                    )
    confirmed = checks.get("confirmedCredits", {})
    require(
        isinstance(confirmed, dict)
        and all(isinstance(v, str) and v.strip() for v in confirmed.values()),
        "confirmedCredits 需逐行注明实际依据",
    )
    for item in pic.get("creditReview", []):
        # 原件中相同署名可能分别对应多张照片。必须逐处给出依据，空行和额外重复仍不能放行。
        if item["reason"] not in ("原件未列明", "原件多处同文") or not confirmed.get(item["line"]):
            issues.append(f"请核对署名（{item['reason']}）{item['line']}")
    return issues


def screens(m, ctx, folder, ref, full, focus=None, *, all_widths=False):
    metrics = []
    # focus 在整篇中定位，限制的是单次请求。优先随翻页分批取回，不截掉长稿后半段的核对项。
    focus = focus or []
    limit = m.tools["render_proof"].get("focus", {}).get("maxItems", 48)
    require(type(limit) is int and limit > 0, "手机校样重点项上限无效")
    for width in (320, 375, 390):
        continuous = all_widths or (width == 375 and full)
        batch = continuous and "pages" in m.tools["render_proof"]
        first = len(metrics)
        measured = []
        offset = 0
        first_height = None
        while offset is not None or len(measured) < len(focus):
            terms = focus[len(measured):len(measured) + limit]
            frame, media = m.invoke(
                "render_proof",
                ticket=ctx["ticket"],
                **ref,
                width=width,
                offset=offset or 0,
                **({"pages": 5} if batch and offset is not None else {}),
                **({"focus": terms} if terms else {}),
            )
            if terms:
                found = frame.pop("focus", [])
                require([item["term"] for item in found] == terms, "校样重点项缺失或顺序变化")
                if measured:
                    base = metrics[first]
                    require(
                        frame["digest"] == base["digest"] and frame["width"] == width
                        and frame["height"] == first_height and _matching_boxes(base, frame),
                        "分批核对时版面已变化，请重取同版校样",
                    )
                measured.extend(found)
            if offset is None:
                # 正文翻完后补查剩余短语，不把重复取回的首屏计作新的页面。
                continue
            pages = frame.pop("frames", None) or [
                {"offset": frame["offset"], "nextOffset": frame["nextOffset"]}
            ]
            if first_height is None:
                first_height = frame["height"]
            require(
                frame["width"] == width
                and frame["height"] == first_height
                and 1 <= len(pages) == len(media) <= 5,
                "校样尺寸或屏数异常",
            )
            # 翻到末屏时浏览器自动回卷。以实际位置拼接，绝不把重叠区当成重复段落。
            for page, item in zip(pages, media, strict=True):
                y, nxt = page["offset"], page["nextOffset"]
                require(
                    offset is not None
                    and 0 <= y <= offset < y + 960
                    and nxt == (y + 960 if y + 960 < first_height else None),
                    "校样翻页不连续",
                )
                if offset:
                    frame.pop("imageBoxes", None)
                local = save_image(folder / f"w{width}-{offset}", item)
                metrics.append({**frame, **page, "localFile": local})
                offset = nxt
            if not continuous:
                offset = None
        if measured:
            metrics[first]["focus"] = measured
    return metrics


def proof(m, args, ctx):
    folder = args.dir
    require(
        not (folder / "save-operation.json").exists(),
        "已有保存操作，请先 verify。下一轮请另开目录",
    )
    plan = load(folder / "plan.json")
    checks = load(folder / "checks.json")
    require(bind(plan) == ctx["bound"], "请勿手改版本，请重读工单")
    if ctx["mode"] != "replay":
        require(
            not any(n in plan for n in ("reference", "frameAccount")),
            "正式稿不能使用隔离回放的参考样式或跨号头尾",
        )
    result = m.call("preview_layout", ticket=ctx["ticket"], plan=plan)
    require(
        result["targetId"] == ctx["target"]
        and result["capability"] == ctx["mode"]
        and not result["saved"],
        "试排范围不符",
    )
    if ctx["mode"] == "replay":
        require(
            result["roundTrip"]["verified"] and result["roundTrip"]["sameHtml"],
            "隔离重开效果不一致",
        )
    put(folder / "trial.json", result)
    issues = inspect_rules(m, ctx, folder, plan, result, checks)
    ref = {"previewId": result["previewId"]}
    dest = folder / ("proof-" + result["digest"][:16])
    dest.mkdir(exist_ok=True, mode=0o700)
    terms = checks.get("keepTogether", [])
    require(
        isinstance(terms, list)
        and all(isinstance(t, str) and t.strip() for t in terms),
        "keepTogether 应为非空短语列表",
    )
    focus = list(dict.fromkeys(checks["bold"] + terms))
    require(
        all(isinstance(t, str) and t.strip() and len(t) <= 160 for t in focus),
        "每个重点短语需为 1 至 160 字的非空文字",
    )
    shots = screens(m, ctx, dest, ref, args.full, focus, all_widths=args.all_widths)
    require(
        all(f["digest"] == result["digest"] for f in shots), "手机校样与本次试排不一致"
    )
    scope = focus_positions(folder, plan, checks)
    inspect_focus(issues, shots, checks, scope)
    layout = inspect_layout(folder, result, checks, shots, issues)
    codes = []
    if checks.get("qr"):
        from qr_check import check

        def capture(width, offset, path):
            return m.call(
                "render_proof",
                ticket=ctx["ticket"],
                **ref,
                width=width,
                offset=offset,
                image=path,
            )

        codes = check(folder, dest, checks["qr"], shots, capture, issues)
    issues = list(dict.fromkeys(issues))
    if any(f["brokenImages"] or f["overflow"] or f["unavailableMedia"] for f in shots):
        issues.append("请排查缺图或页面横向溢出")
    covers = {}
    if plan.get("cover"):
        for crop in ("wide", "square"):
            detail = m.call(
                "inspect_layout",
                ticket=ctx["ticket"],
                **ref,
                cover=crop,
                image=dest / crop,
            )
            require(
                detail["crop"] == crop and detail["hash"] == result["cover"]["hash"],
                "封面与当前校样不一致，请重新试排",
            )
            covers[crop] = detail["localFile"]
    report = {
        "scope": ctx["mode"],
        "code": ctx["code"],
        "target": ctx["target"],
        "ticket": ctx["ticket"],
        "trial": fingerprint(result),
        "plan": fingerprint(plan),
        "rules": fingerprint(checks),
        "review": result["checks"],
        "layout": layout,
        "focusPositions": scope,
        "qr": codes,
        "covers": covers,
        "issues": issues,
        "questions": checks["questions"],
        "state": "需修正"
        if issues
        else ("待确认" if checks["questions"] else "待逐屏审阅"),
        "screenDir": dest.name,
        "screens": shots,
        "template": result["templateName"],
        "parts": result["partCount"],
        "next": "修正后重新试排"
        if issues
        else "请逐屏核对截图、改动段和未用图；待确认问题必须如实列出",
    }
    report["reviewId"] = fingerprint(report)
    put(folder / "review.json", report)
    write_gallery(folder, dest, result["title"], report)
    return {
        **{k: v for k, v in report.items() if k != "screens"},
        "screens": len(shots),
        "gallery": "proof.html",
    }


def _matching_boxes(first, frame):
    """缩放倍数变化可能造成 1 个 CSS 像素的取整差；不放过图序、身份、可见性或版式变化。"""
    if any(
        first.get(key) != frame.get(key)
        for key in (
            "contentWidth",
            "imageCount",
            "brokenImages",
            "overflow",
            "unavailableMedia",
        )
    ):
        return False
    # imageCount 是全页总数。只有可定位的正文原件有 imageBoxes，固定号标、题花可能没有。
    before, after = first.get("imageBoxes"), frame.get("imageBoxes")
    if (
        not isinstance(before, list)
        or not isinstance(after, list)
        or len(before) != len(after)
    ):
        return False
    for a, b in zip(before, after, strict=True):
        if any(
            a.get(k) != b.get(k)
            for k in ("index", "hash", "hidden", "before", "followsText")
        ):
            return False
        if any(abs(a[k] - b[k]) > 1 for k in ("x", "y", "width", "height")):
            return False
    return True


def _reviewed(folder, ctx):
    """补图和选首尾原件都必须来自同一份仍然有效的试排。"""
    trial = load(folder / "trial.json")
    report = load(folder / "review.json")
    plan = load(folder / "plan.json")
    require(
        report["trial"] == fingerprint(trial)
        and report["ticket"] == ctx["ticket"]
        and report["plan"] == fingerprint(plan)
        and bind(plan) == ctx["bound"],
        "校样不属于当前工单或方案已经更新，请重新试排",
    )
    return plan, trial, report


def edges(m, args, ctx):
    """只按排版员已逐图确认的序号更新本地方案，绝不猜测哪些是品牌图。"""
    plan, trial, _ = _reviewed(args.dir, ctx)
    require(
        ctx["mode"] == "replay"
        and plan["mode"] == "forward"
        and plan.get("frames") == "account",
        "仅支持有明确换片头片尾要求的原版转载隔离稿",
    )
    require(
        "omitEdgeImages" in m.tools["preview_layout"]["plan"]["properties"],
        "平台未开放首尾图替换，请暂停并注明原因",
    )
    meta = trial["checks"]["forward"]
    candidates = {i["number"]: i for i in meta["edgeImages"]}
    numbers = args.omit
    require(
        numbers
        and len(set(numbers)) == len(numbers)
        and set(numbers) <= set(candidates),
        "请用 --omit 逐一列出已核对的首尾图号，不能包含正文图或重复图号",
    )
    require(
        all(candidates[n]["side"] in meta.get("replaceableSides", []) for n in numbers),
        "来稿没有明确要求替换所选位置，请保留原图并核对客户指令",
    )
    plan["omitEdgeImages"] = [
        {"number": n, "hash": candidates[n]["hash"]} for n in sorted(numbers)
    ]
    if meta.get("reusableOriginal"):
        # 沿用排版员刚核对的原始图片与文字。过期时交由用户重新检查，不能自动更换来源。
        plan["sourcePreviewId"] = trial["previewId"]
    put(args.dir / "plan.json", plan)
    return {
        "selected": sorted(numbers),
        "next": "仅更新本地方案。重新 proof --all-widths 核对新首尾、正文首图和来源署名。",
    }


def detail(m, args, ctx):
    """以同一校样回执补取高清图，不重新生成或改动原版校样。"""
    _, trial, report = _reviewed(args.dir, ctx)
    frames = [s for s in report["screens"] if s["width"] == args.width]
    require(frames, "请先生成该宽度的校样")
    first = frames[0]
    # 定位到末屏内部，由浏览器回卷到实际底边，兼容高分屏向上、向下取整。
    start = max(0, first["height"] - 2) if args.last else args.offset
    require(
        start is not None and 0 <= start < frames[0]["height"],
        "请传 --last 或有效的 --offset",
    )
    frame, media = m.invoke(
        "render_proof",
        ticket=ctx["ticket"],
        previewId=trial["previewId"],
        width=args.width,
        offset=start,
        pixelRatio=args.ratio,
    )
    delta = frame["height"] - first["height"]
    require(
        frame["digest"] == trial["digest"]
        and frame["digest"] == first["digest"]
        and frame["width"] == args.width
        and frame.get("pixelRatio") == args.ratio
        and abs(delta) <= 1
        and _matching_boxes(first, frame)
        and len(media) == 1
        and 0 <= frame["offset"] <= start < frame["offset"] + 960
        and (
            not args.last
            or (
                frame["nextOffset"] is None
                and frame["offset"] == max(0, frame["height"] - 960)
            )
        ),
        "高清校样与本次正文不一致，不能用于复核",
    )
    path = args.dir / f"detail-{args.width}-{frame['offset']}-{args.ratio}x"
    frame["cssHeightDelta"] = delta
    frame["localFile"] = save_image(path, media[0])
    put(path.with_suffix(".json"), frame)
    return {
        k: frame[k]
        for k in (
            "width",
            "offset",
            "pixelRatio",
            "cssHeightDelta",
            "localFile",
            "brokenImages",
            "overflow",
            "digest",
        )
    }


def read_receipt(m, ctx, data):
    reply = m.call(
        "read_save_receipt", ticket=ctx["ticket"], requestId=data["requestId"]
    )
    if not reply.get("found"):
        return None
    require(
        reply["ticketId"] == ctx["ticket"]
        and reply["id"] == ctx["target"]
        and reply["accountId"] == ctx["account"]
        and reply["digest"] == data["digest"],
        "回执与本轮委托不一致，请停止",
    )
    return reply


def verify(m, args, ctx):
    require(
        ctx["mode"] != "replay", "隔离回放请看 review.json 和 trial.json 中的 roundTrip"
    )
    folder = args.dir
    receipt = None
    if (folder / "save-operation.json").exists():
        receipt = read_receipt(m, ctx, load(folder / "save-operation.json"))
        require(receipt, "暂未查到保存回执。保留原操作号，稍后再 verify，禁止重复建稿")
        put(folder / "receipt.json", receipt)
    opened = m.call("read_canvas", ticket=ctx["ticket"], fresh=True, limit=1)
    require(
        opened["exists"]
        and opened["id"] == ctx["target"]
        and opened["accountId"] == ctx["account"],
        "目标尚未保存或已变",
    )
    require(
        opened.get("reopenCheck")
        == {"text": True, "parts": True, "images": True, "tables": True},
        "重开后正文、图序、表格行数或版块有差异",
    )
    if receipt:
        require(
            receipt["digest"] == opened["storedDigest"]
            and bind(receipt) == bind(opened),
            "当前版本与回执不同，禁止覆盖",
        )
    dest = folder / ("saved-" + opened["storedDigest"][:16])
    dest.mkdir(mode=0o700, exist_ok=True)
    frames = screens(
        m,
        ctx,
        dest,
        {"digest": opened["storedDigest"]},
        args.full,
        all_widths=args.all_widths,
    )
    require(
        all(
            not (v["overflow"] or v["brokenImages"] or v["unavailableMedia"])
            for v in frames
        ),
        "重开校样存在缺图或横向溢出",
    )
    site = m.client.root.split("/_local/")[0]
    result = {
        "code": ctx["code"],
        "title": opened["title"],
        "target": ctx["target"],
        "revision": opened["revision"],
        "nativeRevision": opened["nativeRevision"],
        "reopened": opened["reopenCheck"],
        "receipt": bool(receipt),
        "editor": site + opened["editor"],
        "preview": site + opened["preview"],
        "screens": len(frames),
        "screenDir": dest.name,
    }
    if (folder / "review.json").exists():
        result["questions"] = load(folder / "review.json")["questions"]
    put(folder / "verified.json", dict(result, frames=frames))
    return result


def save(m, args, ctx):
    folder = args.dir
    require(
        ctx["mode"] in ("copy", "edit")
        and ctx["target"]
        and args.target == ctx["target"],
        "需要明确授权和同一 --target，回放不能存稿",
    )
    reviewed = load(folder / "review.json")
    prior = reviewed.pop("reviewId")
    pic = load(folder / "trial.json")
    require(
        prior == args.reviewed == fingerprint(reviewed)
        and reviewed["ticket"] == ctx["ticket"]
        and reviewed["target"] == ctx["target"],
        "请先看本轮校样并传入 --reviewed",
    )
    require(
        not reviewed["issues"]
        and fingerprint(pic) == reviewed["trial"]
        and fingerprint(load(folder / "plan.json")) == reviewed["plan"]
        and fingerprint(load(folder / "checks.json")) == reviewed["rules"],
        "存在未解决错误，或计划与检查结果已变动",
    )
    if (
        reviewed["questions"]
        or pic["checks"]["changedParagraphs"]
        or pic["checks"]["missingImages"]
    ):
        require(
            args.note and args.note.strip(),
            "请逐项核对差异，--note 记录依据及待确认的内容",
        )
    op = folder / "save-operation.json"
    if not op.exists():
        current = m.call("read_canvas", ticket=ctx["ticket"], limit=1)
        require(
            current["id"] == ctx["target"] and bind(current) == ctx["bound"],
            "目标版本已变，请另开目录",
        )
        data = {
            "ticket": ctx["ticket"],
            "requestId": secrets.token_hex(16),
            "targetId": ctx["target"],
            "digest": pic["digest"],
            "previewId": pic["previewId"],
            "acknowledge": pic["checks"],
        }
        put(op, data, first=True)
        put(
            folder / "save-note.json",
            {"reviewId": prior, "note": args.note or ""},
            first=True,
        )
    else:
        data = load(op)
        require(
            data["ticket"] == ctx["ticket"]
            and data["targetId"] == ctx["target"]
            and data["digest"] == pic["digest"]
            and data["previewId"] == pic["previewId"]
            and data["acknowledge"] == pic["checks"],
            "保存数据被改动，停止",
        )
        if read_receipt(m, ctx, data):
            return verify(m, args, ctx)
        # 显式重试也只能复用原请求。已核对版本发生变化时不再写入。
        current = m.call("read_canvas", ticket=ctx["ticket"], limit=1)
        require(bind(current) == ctx["bound"], "版本已变，请查原回执或原生稿件")
    result = m.call("save_layout", **data)
    require(
        result["id"] == ctx["target"] and result["digest"] == pic["digest"],
        "保存回执未匹配，先查回执",
    )
    put(folder / "receipt.json", result)
    return verify(m, args, ctx)


def source_photos(m, ctx, spec, batch, images):
    """先核对同一次响应里的图号、哈希和张数。兼容单图服务器和较大透明图。"""
    if len(batch) > 1 and "numbers" in m.tools["view_image"]:
        try:
            data, media = m.invoke(
                "view_image",
                ticket=ctx["ticket"],
                source=spec,
                numbers=[u["number"] for u in batch],
            )
        except ValueError as exc:
            if not str(exc).startswith("view_image · 413"):
                raise
            half = len(batch) // 2
            return source_photos(m, ctx, spec, batch[:half], images) + source_photos(
                m, ctx, spec, batch[half:], images
            )
        entries = data["images"]
    else:
        entries, media = [], []
        for u in batch:
            item, raw = m.invoke(
                "view_image", ticket=ctx["ticket"], source=spec, number=u["number"]
            )
            require(len(raw) == 1, "来稿图响应不完整")
            entries.append(item)
            media.extend(raw)
    require(len(entries) == len(batch) == len(media), "批量图件数不符，请重读原件")
    require(
        all(
            v["number"] == u["number"] and v["hash"] == u["hash"]
            for v, u in zip(entries, batch, strict=True)
        ),
        "原件图号或内容已变化",
    )
    return [
        dict(item, role="来稿图", localFile=save_image(images / f"I{u['number']}", raw))
        for item, u, raw in zip(entries, batch, media, strict=True)
    ]


def photos(m, args, ctx, *, opened=False):
    folder = args.dir
    images = folder / "photos"
    images.mkdir(exist_ok=True, mode=0o700)
    req = load(folder / "request.json")
    plan = load(folder / "plan.json")
    records = []
    if plan.get("source"):
        spec = plan["source"]
        if opened and (folder / "source.json").is_file():
            parsed = load(folder / "source.json")
        else:
            parsed = m.pages("parse_source", "units", ticket=ctx["ticket"], source=spec)
            put(folder / "source.json", parsed)
        pictures = [u for u in parsed["units"] if u["kind"] == "image"]
        for offset in range(0, len(pictures), 8):
            records.extend(
                source_photos(m, ctx, spec, pictures[offset : offset + 8], images)
            )
    previous = folder / "thread.json"
    batches = [req]
    if req.get("extendedInputs") and previous.is_file():
        batches.extend(load(previous))
    # 每个前序附件用独立前缀，避免与主单 A1 或其他轮次图片重名。
    for parent in batches:
        prior = parent is not req
        prefix = f"R{parent['number']}-" if prior else ""
        for i, file in enumerate(parent["attachments"], 1):
            if file["type"] != "image":
                continue
            item = m.call(
                "view_image",
                ticket=ctx["ticket"],
                id=file["id"],
                image=images / f"{prefix}A{i}",
                **({"fromTicket": parent["ticketId"]} if prior else {}),
            )
            records.append(
                dict(
                    item,
                    role=file.get("purpose", "待区分"),
                    sourceTicket=parent["ticketId"],
                )
            )
    put(images / "index.json", records)
    return {
        "count": len(records),
        "images": "photos/index.json",
        "next": "按序号核对实际图意，参考截图不得进入成稿",
    }


def download(m, args, ctx):
    """只写入指定工作目录，按编号命名，忽略附件名中的路径和控制字符。"""
    entries = load(args.dir / "request.json")["attachments"]
    prefix, origin = "", {}
    if getattr(args, "from_round", None) is not None:
        require(
            m.grant.get("extendedInputs") and (args.dir / "thread.json").is_file(),
            "请先取得扩展盲测的前序来稿",
        )
        rows = [
            r for r in load(args.dir / "thread.json") if r["number"] == args.from_round
        ]
        require(len(rows) == 1, "没有找到获准读取的前序轮次")
        entries = rows[0]["attachments"]
        origin = {"fromTicket": rows[0]["ticketId"]}
        prefix = f"R{args.from_round}-"
    require(args.file and 1 <= args.file <= len(entries), "请传 --file 附件序号")
    entry = entries[args.file - 1]
    ext = Path(entry["name"]).suffix.lower()
    if ext not in (
        ".doc",
        ".docx",
        ".wps",
        ".png",
        ".gif",
        ".webp",
        ".jpg",
        ".jpeg",
        ".pdf",
        ".xlsx",
    ):
        ext = ".bin"
    dest = args.dir / f"{prefix}file-{args.file}{ext}"
    require(not dest.exists(), "原件已保存，请先核对现有文件")
    temp = args.dir / (".download-" + secrets.token_hex(8))
    offset = 0
    checksum = hashlib.sha256()
    expected = None
    try:
        with temp.open("xb") as stream:
            while True:
                piece = m.call(
                    "read_attachment",
                    ticket=ctx["ticket"],
                    id=entry["id"],
                    offset=offset,
                    chunkBytes=524288,
                    **origin,
                )
                if expected is None:
                    expected = (piece["sha256"], piece["size"])
                require(
                    expected == (piece["sha256"], piece["size"])
                    and offset == piece["offset"],
                    "原件分块不一致，请重试",
                )
                block = base64.b64decode(piece["base64"], validate=True)
                stream.write(block)
                checksum.update(block)
                offset += len(block)
                if piece["nextOffset"] is None:
                    break
                require(
                    block and offset == piece["nextOffset"] and offset <= piece["size"],
                    "分块位置不一致",
                )
        require((checksum.hexdigest(), offset) == expected, "原件校验不一致，请重试")
        temp.replace(dest)
    finally:
        temp.unlink(missing_ok=True)
    result = {"file": dest.name, "size": offset, "sha256": checksum.hexdigest()}
    if ext == ".docx":
        # 只清点原件目录，不解压、执行或跟随任何附件链接。文件数、显示次数和正文实拍图数有不同含义。
        try:
            with zipfile.ZipFile(dest) as archive:
                media = [
                    e
                    for e in archive.infolist()
                    if e.filename.startswith("word/media/") and not e.is_dir()
                ]
            result["wordMediaFiles"] = len(media)
            result["hint"] = (
                "与 source.json 的图位和原图比对，避免把重复题花或标志当作缺少的现场照。"
            )
        except zipfile.BadZipFile:
            result["hint"] = "该原件不能作为标准 DOCX 打开，请确认格式及是否加密。"
    put(
        args.dir / f"{prefix}file-{args.file}.json",
        dict(result, attachment=entry["id"], **origin),
    )
    return result


def execute(args):
    started = time.monotonic()
    m = Remote(Client(args.key, args.site))
    result = run(m, args)
    # 计时只统计本命令的墙钟时间和逻辑请求数，不记录参数、附件、密钥或用户身份。
    return {
        **result,
        "timing": {
            "elapsedSeconds": round(time.monotonic() - started, 3),
            "requests": sum(m.calls.values()),
            "byMethod": dict(m.calls),
        },
    }


def run(m, args):
    if args.action == "open":
        result = initialize(m, args)
        if args.attachments:
            files = []
            for n in dict.fromkeys(args.attachments):
                options = argparse.Namespace(dir=args.dir, file=n)
                files.append(download(m, options, load(args.dir / "context.json")))
            result["files"] = files
        if args.photos:
            result["photos"] = photos(
                m, args, load(args.dir / "context.json"), opened=True
            )
        return result
    ctx = load(args.dir / "context.json")
    require(
        ctx["app"] == m.identity and ctx["mode"] == m.grant["capability"],
        "工作目录对应的应用或站点已变，请另开目录",
    )
    if args.action == "file":
        return download(m, args, ctx)
    if args.action == "references":
        require(
            ctx["mode"] == "replay" and args.keyword,
            "需要隔离回放授权与 --keyword 模板关键词",
        )
        refs = m.pages(
            "reference_styles", "templates", ticket=ctx["ticket"], keyword=args.keyword
        )
        put(args.dir / "references.json", refs)
        return {
            "count": refs["total"],
            "details": "references.json",
            "next": "只允许隔离回放使用参考样式",
        }
    return {
        "photos": photos,
        "proof": proof,
        "score": score,
        "edges": edges,
        "detail": detail,
        "save": save,
        "verify": verify,
    }[args.action](m, args, ctx)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "action",
        choices=[
            "open",
            "file",
            "photos",
            "references",
            "proof",
            "score",
            "edges",
            "detail",
            "save",
            "verify",
        ],
    )
    p.add_argument("--key", default=os.environ.get("JXC_KEY_FILE"))
    p.add_argument(
        "--site", default=os.environ.get("JXC_SITE"), required=not os.environ.get("JXC_SITE")
    )
    p.add_argument("--dir", type=Path, required=True)
    p.add_argument("--code")
    p.add_argument("--subject", help="用于历史题材匹配的当前原稿标题或题材")
    p.add_argument(
        "--omit", nargs="+", type=int, help="edges 指定经核对要移除的全部原文首尾图号"
    )
    p.add_argument(
        "--width",
        type=int,
        choices=(320, 375, 390),
        default=375,
        help="detail 的排版宽度",
    )
    p.add_argument(
        "--ratio", type=int, choices=(2, 3), default=3, help="detail 的设备像素比"
    )
    location = p.add_mutually_exclusive_group()
    location.add_argument(
        "--offset", type=int, help="detail 的页面起点，单位为 CSS 像素"
    )
    location.add_argument("--last", action="store_true", help="detail 复核完整最后一屏")
    p.add_argument(
        "--thread", action="store_true", help="仅取相同稿号中本轮之前有权查看的工单"
    )
    p.add_argument("--file", type=int)
    p.add_argument("--from-round", type=int, help="file 命令读取同稿指定前序轮次的附件")
    p.add_argument(
        "--attachments",
        type=int,
        nargs="+",
        help="open 时同时下载指定附件序号并核对原件摘要",
    )
    p.add_argument("--keyword")
    p.add_argument("--source", type=Path)
    p.add_argument("--target")
    p.add_argument("--reviewed")
    p.add_argument("--note")
    p.add_argument("--full", action="store_true", help="同时取得 375 宽全部手机校样")
    p.add_argument(
        "--all-widths",
        action="store_true",
        help="完整获取三种宽度的每一屏，打开 proof.html 核对",
    )
    p.add_argument(
        "--photos", action="store_true", help="开工同时取本单图片，不重复解析原件"
    )
    args = p.parse_args()
    if args.from_round is not None and args.action != "file":
        p.error("--from-round 只能和 file 一起用")
    if not args.key:
        p.error("请指定 --key 或设置 JXC_KEY_FILE 文件路径")
    os.umask(0o077)
    try:
        value = execute(args)
        print(json.dumps(value, ensure_ascii=False, indent=2))
        return 2 if value.get("issues") else 0
    except (ValueError, KeyError, TypeError, OSError) as e:
        print(str(e), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
