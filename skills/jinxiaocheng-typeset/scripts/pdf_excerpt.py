"""按物理页查阅本单 PDF。保留原页文字、取舍记录和来源摘要，不联网，不执行 PDF 内的操作。"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
from itertools import pairwise
from pathlib import Path

from workspace import fingerprint, load, put, require


def _file(folder, number):
    require(type(number) is int and number > 0, "请提供附件序号")
    receipt = load(folder / f"file-{number}.json")
    path = folder / f"file-{number}.pdf"
    entries = load(folder / "request.json")["attachments"]
    require(
        number <= len(entries)
        and entries[number - 1]["id"] == receipt["attachment"]
        and path.name == receipt["file"],
        "PDF 与本单下载凭据不符",
    )
    require(
        path.stat().st_size == receipt["size"]
        and hashlib.sha256(path.read_bytes()).hexdigest() == receipt["sha256"],
        "PDF 已变，请重取原件",
    )
    return path, receipt["sha256"]


def _read_pages(path):
    try:
        from pypdf import PdfReader
    except ImportError:
        # 优先使用本机已有的工具，不上传文档或自动安装依赖。附件名作为参数，不能拼入脚本。
        tool = shutil.which("pdftotext")
        if not tool and sys.platform == "darwin" and (swift := shutil.which("swift")):
            script = """
import Foundation
import PDFKit
guard let doc = PDFDocument(url:URL(fileURLWithPath:CommandLine.arguments.last!)),
      !doc.isLocked, doc.pageCount > 0, doc.pageCount <= 600 else {exit(1)}
let pages = (0..<doc.pageCount).map { doc.page(at:$0)?.string ?? "" }
FileHandle.standardOutput.write(try JSONEncoder().encode(pages))
"""
            data = subprocess.run(
                [swift, "-e", script, str(path.resolve())],
                check=False,
                capture_output=True,
                timeout=60,
            )
            require(data.returncode == 0, "PDFKit 无法读取，请核对原文件或使用 pypdf")
            return json.loads(data.stdout)
        require(
            tool,
            "本机需安装 pypdf 或 Poppler 的 pdftotext 才能读取 PDF。也可手工检查原件，勿把扫描件当作空稿。",
        )
        proc = subprocess.run(
            [tool, "-enc", "UTF-8", str(path.resolve()), "-"],
            capture_output=True,
            check=False,
            timeout=45,
        )
        require(proc.returncode == 0, "无法读取 PDF，请检查加密或文件损坏")
        pages = proc.stdout.decode("utf-8").split("\f")
        return pages[:-1] if pages and not pages[-1].strip() else pages
    try:
        pdf = PdfReader(path)
        require(
            not pdf.is_encrypted and 0 < len(pdf.pages) <= 600,
            "请先核实 PDF 页数及是否加密",
        )
        return [p.extract_text() or "" for p in pdf.pages]
    except Exception as exc:
        raise ValueError("无法提取 PDF，请检查页数、加密、字体和原始页面") from exc


def _compact(text):
    return re.sub(r"[\s\u200b-\u200f\ufeff]+", "", unicodedata.normalize("NFKC", text))


def _prepare(text, strip):
    # 保留汉字、标点和英文单词间的空格，只转换全角数字、英文字母和算符。
    text = re.sub(r"[０-９Ａ-Ｚａ-ｚ＋－／％]", lambda m: chr(ord(m[0]) - 65248), text)
    footer = ""
    if strip:
        # 少数版面按字形而非阅读顺序导出页脚，PDFKit 会先给出十位、横线，再换行给个位。
        # 仅处理明确选择去页码的独立末行，并将实际删掉的字符返回，不能全篇清除数字或横线。
        match = re.search(
            r"(?:^|\n)[ \t]*(?:[—–-]\s*[0-9]{1,4}\s*[—–-]|[0-9]{1,3}—[ \t]*\n[ \t]*[0-9]\s*—)\s*$",
            text,
        )
        if match:
            footer = match[0].strip()
            text = text[: match.start()]
    return re.sub(r"[\r\n\u3000\u200b\ufeff]", "", text).strip(), footer


def extract(folder, number, find=None, pages=None, strip=False, first=None, last=None):
    path, digest = _file(folder, number)
    original = _read_pages(path)
    require(
        any(s.strip() for s in original), "PDF 没有可读文字，请逐页看扫描图，勿凭空补段"
    )
    if find:
        key = _compact(find)
        require(key, "请输入正文关键词")
        hits = [
            {"page": i, "start": _compact(s)[:76]}
            for i, s in enumerate(original, 1)
            if key in _compact(s)
        ]
        return {
            "count": len(original),
            "hits": hits,
            "next": "页码指文件中的实际位置，从 1 开始。先排除目录和相邻条目，再选页。",
        }
    require(
        pages and re.fullmatch(r"\d{1,4}(?:-\d{1,4})?", pages), "页码示例 8 或 8-10"
    )
    start, stop = map(int, pages.split("-") if "-" in pages else [pages] * 2)
    require(
        1 <= start <= stop <= len(original) and stop - start < 50,
        "每次请选择 1 至 50 个连续的物理页",
    )
    selected = []
    for i in range(start, stop + 1):
        raw = original[i - 1]
        text, footer = _prepare(raw, strip)
        require(
            text and "\ufffd" not in text,
            "存在空页或乱码，需看原页确认，不能直接采用文字提取结果",
        )
        selected.append({"page": i, "raw": raw, "text": text, "footer": footer})
    text = "".join(x["text"] for x in selected)
    if first:
        require(text.count(first) == 1, "起始文字需在所选页内唯一出现")
        text = text[text.index(first) :]
    if last:
        require(text.count(last) == 1, "结束文字需在所选范围内唯一出现")
        text = text[: text.index(last) + len(last)]
    result = {
        "file": number,
        "sha256": digest,
        "pages": selected,
        "first": first,
        "last": last,
        "text": text,
    }
    ref = fingerprint(result)[:24]
    put(folder / f"pdf-{ref}.json", result)
    put(folder / f"pdf-{ref}.txt", text)
    return {
        "reference": ref,
        "characters": len(_compact(text)),
        "start": text[:65],
        "end": text[-65:],
        "removed": [r["footer"] for r in selected if r["footer"]],
        "joins": [
            a["text"][-14:] + " | " + b["text"][:14] for a, b in pairwise(selected)
        ],
        "next": "先按原页复核跨页接词、标题、脚注及编号，再用 Draft.excerpt(reference) 取文本并核对导出。",
    }


def read_excerpt(folder, reference):
    require(
        isinstance(reference, str) and re.fullmatch("[a-f0-9]{24}", reference),
        "摘录标识不符",
    )
    data = load(folder / f"pdf-{reference}.json")
    _, digest = _file(folder, data["file"])
    require(
        data["sha256"] == digest and fingerprint(data)[:24] == reference,
        "摘录内容或原件已变，请重新核对",
    )
    return data["text"]


def inspect_excerpts(folder, refs, body, issues):
    require(
        isinstance(refs, list) and len(refs) <= 40, "excerpts 应为已核对的摘录标识列表"
    )
    for ref in refs:
        n = _compact(body).count(_compact(read_excerpt(folder, ref)))
        if n != 1:
            issues.append(
                "正文未完整且唯一保留 PDF 摘录 " + ref + "，请核对范围、顺序和跨页衔接"
            )


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dir", type=Path, required=True)
    ap.add_argument("--file", type=int, required=True)
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--find")
    group.add_argument("--pages")
    ap.add_argument("--first")
    ap.add_argument("--last")
    ap.add_argument(
        "--strip-folios",
        action="store_true",
        help="仅移除页尾单独的横线夹数字页码，返回删除项请逐项核实",
    )
    options = ap.parse_args()
    os.umask(0o077)
    try:
        value = extract(
            options.dir,
            options.file,
            options.find,
            options.pages,
            options.strip_folios,
            options.first,
            options.last,
        )
        print(json.dumps(value, ensure_ascii=False, indent=2))
    except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
