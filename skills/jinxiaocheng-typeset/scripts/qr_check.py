"""离线对照原图与手机截图中的二维码。只比较内容摘要，绝不访问二维码目的地。"""

import hashlib
import json
import shutil
import subprocess
import sys

from workspace import load, require


def _digests(files):
    try:
        import zxingcpp
        from PIL import Image
    except ImportError:
        swift = shutil.which("swift") if sys.platform == "darwin" else None
        require(
            swift,
            "未找到离线二维码识读器。请安装 Pillow 与 zxing-cpp，或用具备 Swift 的 macOS 复核",
        )
        # 仅处理本单图片文件，子进程不输出扫码原文。
        script = """
import Foundation
import CoreImage
import CryptoKit
guard let reader=CIDetector(ofType:CIDetectorTypeQRCode,context:nil,options:[CIDetectorAccuracy:CIDetectorAccuracyHigh]) else { exit(1) }
struct Source: Decodable { let path:String; let box:[Int]? }
let paths=try JSONDecoder().decode([Source].self, from:FileHandle.standardInput.readDataToEndOfFile())
let codes=paths.map { src -> [String] in
    guard var image=CIImage(contentsOf:URL(fileURLWithPath:src.path)) else {return []}
    if let b=src.box {
        image=image.cropped(to:CGRect(x:b[0],y:Int(image.extent.height)-b[1]-b[3],width:b[2],height:b[3]))
    }
    return reader.features(in:image).compactMap { feature -> String? in
        guard let message=(feature as? CIQRCodeFeature)?.messageString else {return nil}
        return SHA256.hash(data: Data(message.utf8)).map { String(format:"%02x",$0) }.joined()
    }
}
FileHandle.standardOutput.write(try JSONEncoder().encode(codes))
"""
        proc = subprocess.run(
            [swift, "-e", script],
            input=json.dumps(
                [{"path": str(f.resolve()), "box": box} for f, box in files]
            ).encode(),
            check=False,
            capture_output=True,
            timeout=60,
        )
        require(proc.returncode == 0, "本机二维码识读器不可用，请用本地工具逐档检查")
        return json.loads(proc.stdout)
    result = []
    for path, box in files:
        with Image.open(path) as image:
            if box:
                x, y, w, h = box
                image = image.crop((x, y, x + w, y + h))
            values = zxingcpp.read_barcodes(
                image, formats=zxingcpp.BarcodeFormat.QRCode
            )
            result.append(
                [hashlib.sha256(v.bytes).hexdigest() for v in values if v.valid]
            )
    return result


def _bounds(folder, numbers, shots):
    images = load(folder / "photos" / "index.json")
    for n in numbers:
        matched = [
            i for i in images if i.get("role") == "来稿图" and i.get("number") == n
        ]
        require(len(matched) == 1, f"请先用 photos 取得原件 I{n}")
        source = matched[0]
        require(source["localFile"] in [f"I{n}.jpg", f"I{n}.png"], "原件图片索引异常")
        original = folder / "photos" / source["localFile"]
        windows = []
        for width in (320, 375, 390):
            first = next(s for s in shots if s["width"] == width and not s["offset"])
            boxes = [
                b
                for b in first.get("imageBoxes", [])
                if b["hash"] == source["hash"] and not b["hidden"]
            ]
            require(
                len(boxes) == 1 and boxes[0]["height"] <= 960,
                f"{width} 像素下无法唯一定位单屏问卷码 I{n}",
            )
            windows.append((width, boxes[0]))
        yield n, original, windows


def check(folder, dest, numbers, shots, capture, issues):
    """优先使用完整覆盖图位的既有截图。二维码横跨两屏时只补该处，不再整篇重排。"""
    if not numbers:
        return []
    require(
        isinstance(numbers, list)
        and len(numbers) <= 8
        and all(type(n) is int and n > 0 for n in numbers),
        "qr 数组限 1 至 8 个原件图号",
    )
    files = []
    details = []
    try:
        for n, original, windows in _bounds(folder, numbers, shots):
            files.append((original, None))
            rows = []
            for w, box in windows:
                mid = box["y"] + box["height"] / 2
                pages = [
                    s
                    for s in shots
                    if s["width"] == w
                    and s["offset"] <= box["y"]
                    and s["offset"] + 960 >= box["y"] + box["height"]
                ]
                if pages:
                    page = min(pages, key=lambda p: abs(mid - p["offset"] - 480))
                else:
                    page = capture(w, max(0, int(mid - 480)), dest / f"qr-{n}-{w}")
                    require(
                        page["digest"] == shots[0]["digest"] and page["width"] == w,
                        "二维码校样已变化，请重新试排",
                    )
                # 只认指定图的可见区域。首图海报和固定片尾可能各有不同的二维码。
                files.append(
                    (
                        dest / page["localFile"],
                        [
                            box["x"],
                            box["y"] - page["offset"],
                            box["width"],
                            box["height"],
                        ],
                    )
                )
                rows.append({"width": w, "file": page["localFile"]})
            details.append({"image": n, "screens": rows})
        answers = _digests(files)
        require(len(answers) == len(files), "二维码响应不完整")
        for i, result in enumerate(details):
            original = answers[i * 4]
            for j, row in enumerate(result["screens"]):
                row["matches"] = (
                    len(original) == 1 and original[0] in answers[4 * i + 1 + j]
                )
                if not row["matches"]:
                    issues.append(
                        f"{row['width']} 像素下二维码 I{result['image']} 未识读或与原件不符"
                    )
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        issues.append(f"二维码未核实，请逐档复核。{exc}")
    return details
