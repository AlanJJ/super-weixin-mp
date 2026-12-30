"""按已核对的逐单方案做隔离回放。命令没有保存、反馈、微信或发布入口。"""

import argparse
import os
import re
import sys
from pathlib import Path

from jxc import Client, Error
from workspace import bind, fingerprint, load, proof, put, require


def signature(row):
    return {
        q: row[q]
        for q in (
            "ticketId",
            "ticketRevision",
            "postId",
            "accountId",
            "sourceRevision",
            "status",
        )
    }


def simulate(client, job, path, report_dir):
    request = load(path)
    ticket = job["ticketId"]
    report_dir.mkdir(mode=0o700, exist_ok=True)
    out = report_dir / "check.json"
    key = fingerprint([signature(job), request])
    if out.exists():
        old = load(out)
        if (
            old.get("revisionKey") == key
            and old.get("verified")
            and (report_dir / "proof.html").is_file()
        ):
            return old
        raise ValueError("已有不同版本的回放结果，请另开输出目录")
    base = "jobs/" + ticket
    before = client.call(base + "/canvas")
    require(
        before["capability"] == "replay" and not before["exists"] and not before["id"],
        "回放不能有可写目标",
    )
    require(
        request.get("mode") == "compose" and bind(request) == bind(before),
        "请按本轮工单版本重新核对完整方案",
    )
    # 不从线上完成稿拼接输入。指定的原件、版块和后续返修都由本轮排版方案明确提供。
    result = client.call(
        base + "/preview", {"plan": request, "includeMedia": True, "roundTrip": True}
    )
    require(
        result["capability"] == "replay"
        and not result["saved"]
        and result["roundTrip"]["verified"],
        "隔离检查未通过",
    )
    require(result["title"] == request["title"], "试排标题与方案不一致")
    check = {
        "code": job["code"],
        "revisionKey": key,
        "verified": True,
        "digest": result["digest"],
        "template": result["templateName"],
        "sameHtml": result["roundTrip"]["sameHtml"],
        "checks": result["checks"],
        "unavailable": len(result["unavailableMedia"]),
        "parts": len(result["parts"]),
        "tableRows": result["tables"],
    }
    put(report_dir / "proof.html", proof(result))
    put(out, check)
    return check


def replay(client, plans, directory):
    rows = list(client.jobs())
    require(
        rows and all(x["capability"] == "replay" and not x["targetId"] for x in rows),
        "只接受隔离回放凭证",
    )
    wanted = {x["ticketId"]: x for x in rows}
    files = {p.stem: p for p in plans.glob("*.json")}
    require(
        files and not (set(files) - set(wanted)),
        "输入目录需按完整 ticketId 放置已授权的方案 JSON",
    )
    require(all(re.fullmatch("[a-f0-9]{32}", k) for k in files), "方案文件名无效")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    identity = {"application": fingerprint([client.root, client.call("me")["id"]])}
    identity_path = directory / "application.json"
    if not identity_path.exists():
        put(identity_path, identity, first=True)
    require(load(identity_path) == identity, "输出目录属于另一个应用")
    completed = []
    errors = []
    # 同篇按原工单顺序串行执行，遇到业务冲突或资源异常，单列原因，不能把失败算作核准。
    blocked = set()
    for row in sorted(rows, key=lambda j: (j["postId"], j["number"])):
        ticket = row["ticketId"]
        if ticket not in files:
            continue
        try:
            require(row["postId"] not in blocked, "前一轮失败，请先核对本篇更早的工单")
            item = simulate(client, row, files[ticket], directory / ticket)
            completed.append(item)
            print(
                row["code"],
                "待核对"
                if item["unavailable"] or not item["sameHtml"]
                else "已隔离重开",
                flush=True,
            )
        except (ValueError, Error, KeyError, OSError) as e:
            blocked.add(row["postId"])
            errors.append({"code": row["code"], "message": str(e)})
            if isinstance(e, Error) and e.status in (401, 429, 502, 503, 504):
                break
    after = {r["ticketId"]: r for r in client.jobs()}
    changed = [
        v["code"]
        for k, v in wanted.items()
        if k not in after or signature(after[k]) != signature(v)
    ]
    report = {
        "authorized": len(rows),
        "planned": len(files),
        "verified": len(completed),
        "results": completed,
        "errors": errors,
        "changedDuringRun": changed,
        "notPlanned": [r["code"] for t, r in wanted.items() if t not in files],
    }
    put(directory / "report.json", report)
    print(
        "已核对",
        len(completed),
        "/",
        len(files),
        "单。请复核报告中的未覆盖、改动与缺图。",
    )
    return int(
        bool(
            errors
            or changed
            or len(completed) != len(files)
            or any(x["unavailable"] or not x["sameHtml"] for x in completed)
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", type=Path, required=True)
    parser.add_argument("--plans", type=Path, required=True)
    parser.add_argument("--key", default="client.key")
    parser.add_argument("--site", default=os.environ.get("JXC_SITE"))
    args = parser.parse_args()
    if not args.site:
        parser.error("请指定可信工作台地址")
    try:
        return replay(Client(args.key, args.site), args.plans, args.dir)
    except (OSError, ValueError, KeyError, Error) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
