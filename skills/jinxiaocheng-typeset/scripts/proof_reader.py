"""本地核对手机校样的原件图位、段落与截图接缝，不请求外链。"""

import re
from html import escape

from workspace import load, put, require


def compact(s):
    return "".join(s.split()).replace("\u200b", "")


def _paragraphs(units, numbers, title, body, issues):
    """有些工单只要原件的某一版。按原始清单核对选中的段落，不用当前排版方案反推。"""
    require(
        isinstance(numbers, list) and all(type(n) is int and n > 0 for n in numbers),
        "paragraphs 应为按要求保留的文字段号数组",
    )
    text = {u["number"]: compact(u["text"]) for u in units if u["kind"] == "text"}
    offset = 0
    for i, n in enumerate(numbers):
        require(n in text, f"原件无文字段落 T{n}")
        if i == 0 and text[n] == compact(title):
            continue
        pos = body.find(text[n], offset)
        if pos < 0:
            issues.append(f"原文 T{n} 缺失、改字或顺序不符")
        else:
            offset = pos + len(text[n])


def _positions(frame, index, placements, issues):
    # 相同素材可能作为图标复用。只按正文实际使用顺序匹配，证据不唯一时交给人工核对。
    width = frame["width"]
    identifiers = [index[n]["hash"] for n in placements]
    selected = set(identifiers)
    boxes = [b for b in frame.get("imageBoxes", []) if b.get("hash") in selected]
    if [b["hash"] for b in boxes] != identifiers:
        issues.append(
            f"{width} 像素下无法唯一对应原件图位，请核对当前服务版本和正文截图"
        )
        return {}
    positions = {}
    for n, box in zip(placements, boxes, strict=True):
        if box["hidden"] or box["x"] < -1 or box["x"] + box["width"] > width + 1:
            issues.append(f"{width} 像素下原件 I{n} 被隐藏或横向越界")
        positions.setdefault(n, []).append(box)
    return positions


def _geometry(frame, positions, pairs, after, issues):
    width = frame["width"]

    def one(n):
        hits = positions.get(n, [])
        if len(hits) != 1:
            issues.append(f"{width} 像素下 I{n} 不是唯一图位，不能证明位置")
            return None
        return hits[0]

    rows = []
    for pair in pairs:
        require(
            isinstance(pair, list)
            and len(pair) == 2
            and all(type(n) is int and n > 0 for n in pair),
            "sideBySide 应为两图编号组成的数组，例如 [[1,2]]",
        )
        a, b = map(one, pair)
        if not a or not b:
            continue
        overlap = min(x["y"] + x["height"] for x in (a, b)) - max(a["y"], b["y"])
        aligned = (
            overlap >= min(a["height"], b["height"]) * 0.8
            and a["x"] + a["width"] <= b["x"] + 1
        )
        if not aligned:
            issues.append(f"{width} 像素下 I{pair[0]}、I{pair[1]} 没有按左右顺序并排")
        rows.append(
            {
                "images": pair,
                "widths": [a["width"], b["width"]],
                "heights": [a["height"], b["height"]],
                "aligned": aligned,
            }
        )
    following = []
    for key, suffix in after.items():
        require(
            key.isdigit()
            and isinstance(suffix, str)
            and 0 < len(compact(suffix)) <= 100,
            "afterText 用图片序号和前一句末尾 1 至 100 字",
        )
        box = one(int(key))
        if box is None:
            continue
        if (
            not compact(box["before"]).endswith(compact(suffix))
            or box.get("followsText") is False
        ):
            issues.append(f"{width} 像素下 I{key} 未紧跟指定原句")
        else:
            following.append(int(key))
    return {"width": width, "pairs": rows, "afterText": following}


def _block_locations(text, rows):
    # 同一句既是标题又在正文被引用时，只有前后两次按稿件顺序定位到同一位置，才认定段落。
    left, right = {}, {}
    lo, hi = 0, len(text)
    for i, paragraph in rows.items():
        at = text.find(paragraph, lo)
        if at >= 0:
            left[i] = at
            lo = at + len(paragraph)
    for i, paragraph in reversed(rows.items()):
        at = text.rfind(paragraph, 0, hi)
        if at >= 0:
            right[i] = at
            hi = at
    return {i: pos for i, pos in left.items() if right.get(i) == pos}


def focus_positions(folder, plan, checks):
    """按整段原文定位同行和加粗要求。相同词句还在正文中出现时不能混用题签的检测结果。"""
    if plan.get("mode") != "compose":
        return {}
    text = compact((folder / "body.txt").read_text(encoding="utf-8"))
    source = folder / "source.json"
    units = load(source)["units"] if source.is_file() else []
    originals = {u["number"]: u["text"] for u in units if u["kind"] == "text"}
    requested, rows = {}, {}
    for i, block in enumerate(plan["blocks"]):
        if block["kind"] in ("image", "divider", "table"):
            continue
        paragraph = compact(block.get("text") or originals.get(block.get("number"), ""))
        if paragraph:
            rows[i] = paragraph
        for key in ("keepTogether", "bold"):
            for term in block.get(key, []):
                if term not in checks.get(key, []):
                    continue
                requested.setdefault((key, term), []).append(i)
    if not requested:
        return {}
    positions = _block_locations(text, rows)
    result = {}
    for (key, term), paragraphs in requested.items():
        phrase = compact(term)
        if not phrase:
            continue
        starts = [m.start() for m in re.finditer(re.escape(phrase), text)]
        indices = set()
        for key_id in paragraphs:
            paragraph = rows.get(key_id, "")
            if phrase not in paragraph or key_id not in positions:
                indices.clear()
                break
            lo = positions[key_id]
            hi = lo + len(paragraph)
            indices.update(
                i
                for i, pos in enumerate(starts)
                if lo <= pos and pos + len(phrase) <= hi
            )
        # 浏览器最多报告 12 个命中。段落不唯一、命中数不匹配时必须标出，不能挑一个通过。
        result.setdefault(key, {})[term] = {
            "count": len(starts),
            "indices": sorted(indices),
        }
    return result


def inspect_layout(folder, pic, checks, shots, issues):
    """图序只能说明图存在。逐档用浏览器的图框坐标验证并排，按真实图前文字核对码位。"""
    body = compact((folder / "body.txt").read_text(encoding="utf-8"))
    if checks.get("excerpts"):
        from pdf_excerpt import inspect_excerpts

        inspect_excerpts(folder, checks["excerpts"], body, issues)
    paragraphs = checks.get("paragraphs", [])
    pairs = checks.get("sideBySide", [])
    after = checks.get("afterText", {})
    require(
        isinstance(after, dict) and isinstance(pairs, list), "请核对图组和图前原句格式"
    )
    if not (paragraphs or pairs or after):
        return []
    require(
        (folder / "source.json").is_file(), "核对原件段落和图片前请先 open 读取此版原件"
    )
    units = load(folder / "source.json")["units"]
    _paragraphs(units, paragraphs, pic["title"], body, issues)
    if not (pairs or after):
        return []
    index = {u["number"]: u for u in units if u["kind"] == "image"}
    placements = pic["checks"].get("placements", [])
    require(all(n in index for n in placements), "图号与本次原件不匹配，请重新读取")
    results = []
    for f in shots:
        if f["offset"]:
            continue
        positions = _positions(f, index, placements, issues)
        results.append(_geometry(f, positions, pairs, after, issues))
    return results


def write_gallery(folder, dest, title, report):
    """本机照片只从已核对的目录加载。按真实 offset 去掉末屏回卷，不对图片本身裁剪或改写。"""
    columns = []
    for width in (320, 375, 390):
        frames = [x for x in report["screens"] if x["width"] == width]
        pages = []
        end = 0
        for f in frames:
            y = f["offset"]
            require(
                y <= end < y + 960
                and re.fullmatch(r"w\d+-\d+\.(?:jpg|png)", f["localFile"]),
                "手机校样缺页",
            )
            top = end - y
            pages.append(
                f'<div class="screen"><img width="{width}" height="960" style="margin-top:-{top}px" src="{escape(dest.name)}/{f["localFile"]}" alt="{width} 像素，高度 {y}"></div>'
            )
            end = y + 960
        note = "全篇" if frames[-1]["nextOffset"] is None else "仅首屏"
        columns.append(
            f'<section style="width:{width}px"><h2>{width} px · {note}</h2>{"".join(pages)}</section>'
        )
    notes = report["issues"] + report["questions"]
    warn = "".join(f"<li>{escape(s)}</li>" for s in notes)
    # 封面是独立取景。只用这一次校样明确返回的两张图，不能从目录猜上一次的封面。
    crops = []
    for key, caption in (("wide", "头条封面 · 2.35∶1"), ("square", "分享小图 · 1∶1")):
        filename = report.get("covers", {}).get(key)
        if filename:
            require(filename in (key + ".jpg", key + ".png"), "封面校样文件名无效")
            crops.append(
                f'<figure><img src="{escape(dest.name)}/{filename}" alt="{caption}"><figcaption>{caption}</figcaption></figure>'
            )
    preview = (
        ('<aside aria-label="独立封面取景">' + "".join(crops) + "</aside>")
        if crops
        else ""
    )
    code_notes = []
    for item in report.get("qr", []):
        hits = sum(bool(s.get("matches")) for s in item["screens"])
        code_notes.append(f"图 {int(item['image'])} 二维码离线核对 {hits}/3")
    summary = "　·　".join(code_notes)
    label = (
        "隔离回放 · 未存稿"
        if report["scope"] == "replay"
        else "试排 · 本页不代表已经保存"
    )
    page = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src 'self' file:; style-src 'unsafe-inline'">
<title>{escape(title)} · 手机校样</title>
<style>body{{font:15px/1.7 system-ui,sans-serif;margin:0;padding:22px;background:#f3f5f5;color:#142d32}}
header,main{{max-width:1150px;margin:auto}}h1{{font-size:22px;line-height:1.5;margin:.45em 0}}
header small{{color:#225b60}}ul{{color:#973a19;padding-left:18px}}main{{display:flex;align-items:flex-start;gap:20px;overflow-x:auto;padding-bottom:20px}}
section{{flex:none;background:white;border-radius:12px;overflow:hidden;border:1px solid #d8e3e2}}
h2{{font-size:14px;padding:10px 16px;margin:0;background:#e2eeeb}}.screen{{overflow:hidden}}img{{display:block}}
aside{{display:flex;align-items:start;gap:16px;flex-wrap:wrap;margin:12px 0 20px}}
figure{{margin:0}}figure img{{height:116px;max-width:100%;object-fit:contain;border:1px solid #d8e3e2;border-radius:8px}}
figcaption{{font-size:13px;color:#446664;margin-top:4px}}
@media(max-width:740px){{body{{padding:12px}}main{{scroll-snap-type:x proximity}}section{{scroll-snap-align:start}}}}
</style>
<header><small>{escape(report["code"])}　{label}</small><h1>{escape(title)}</h1>
<div>{escape(report["template"])}　·　{escape(report["state"])}</div><div>{summary}</div><ul>{warn}</ul>{preview}</header>
<main>{"".join(columns)}</main></html>"""
    put(folder / "proof.html", page)
