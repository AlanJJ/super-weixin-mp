"""给能写 Python 的排版员。使用已解析原件生成本地整篇试排计划，不联网、不保存线上。"""

from pathlib import Path

from workspace import bind, load, put, require


class Draft:
    def __init__(self, folder, title, *, style, frames="account"):
        self.folder = Path(folder)
        self.ctx = load(self.folder / "context.json")
        previous = load(self.folder / "plan.json")
        require(
            previous["mode"] == "compose" and self.ctx["mode"] != "edit",
            "此助手用于独立新稿，已有原稿请用 patch",
        )
        require(
            not (self.folder / "save-operation.json").exists(),
            "已进入保存阶段，请勿更改此轮",
        )
        require(bind(previous) == self.ctx["bound"], "当前工作目录版本不符")
        styles = load(self.folder / "styles.json")
        require(styles["accountId"] == self.ctx["account"], "模板目录与工单不匹配")
        self.units = load(self.folder / "source.json")["units"]
        self.index = {(u["kind"], u["number"]): u for u in self.units}
        self.blocks = []
        self.plan = dict(
            self.ctx["bound"],
            mode="compose",
            source=previous["source"],
            title=title,
            templateId="plain",
            frames=frames,
            blocks=self.blocks,
        )
        if style != "plain":
            matches = [
                t for t in styles["templates"] if style == t["id"] or style == t["name"]
            ]
            if not matches and style:
                matches = [t for t in styles["templates"] if style in t["name"]]
            require(
                len(matches) == 1,
                "本号模板不唯一或不存在，请从 styles.json 核对名称和版次",
            )
            self.plan.update(
                templateId=matches[0]["id"], templateRevision=matches[0]["revision"]
            )
        self.checks = {
            "must": [],
            "forbid": [],
            "bold": [],
            "placements": [],
            "tableRows": [],
            "questions": [],
            "keepTogether": [],
            "sideBySide": [],
            "afterText": {},
        }

    def text(self, n):
        return self.index["text", n]["text"]

    def excerpt(self, reference):
        """返回已核定的 PDF 摘录。排版员可按标题和段落分块，校样仍按整段原文核对。"""
        from pdf_excerpt import read_excerpt

        value = read_excerpt(self.folder, reference)
        self.checks.setdefault("excerpts", []).append(reference)
        return value

    def add(self, value, kind="body", **style):
        """数字为原文段号，文字为新标题或明确允许修改的句子。"""
        require(
            kind
            in (
                "body",
                "heading",
                "subheading",
                "lead",
                "caption",
                "source",
                "subtitle",
                "main",
                "quote",
            ),
            "文字角色无效",
        )
        phrase = self.text(value) if isinstance(value, int) else value
        require(isinstance(phrase, str) and phrase.strip(), "文字不可为空")
        for key in ("bold", "keepTogether"):
            terms = style.get(key, [])
            require(isinstance(terms, list), key + " 应为词句列表")
            for term in terms:
                require(
                    isinstance(term, str) and term.strip() and term in phrase,
                    "该段原件中找不到指定词句 " + str(term),
                )
                if term not in self.checks[key]:
                    self.checks[key].append(term)
        if "icon" in style:
            self._picture(style["icon"])
        row = {"kind": kind, **style}
        row["number" if isinstance(value, int) else "text"] = value
        self.blocks.append(row)

    def _picture(self, n):
        require(("image", n) in self.index, f"原件中没有图片 I{n}")
        self.checks["placements"].append(n)

    def image(self, n, *, after=None, verify_qr=False, **style):
        self._picture(n)
        if verify_qr:
            self.checks.setdefault("qr", []).append(n)
        if after is not None:
            require(
                isinstance(after, str)
                and after.strip()
                and len("".join(after.split())) <= 100,
                "请填图片前面一句的末尾，最长 100 字",
            )
            self.checks["afterText"][str(n)] = after
        self.blocks.append(dict(kind="image", number=n, **style))

    def pair(self, left, right, *, left_percent=None):
        # 图组索引取第一张照片在原始计划中的零基位置，避免手算偏移。
        options = {}
        if left_percent == "auto":
            # 以原图的宽高比分配列宽，留出两列各自的内边距，避免横图和竖图各占一半。
            a, b = (self.index["image", n] for n in (left, right))
            wa, wb = a["width"] / a["height"], b["width"] / b["height"]
            left_percent = max(25, min(75, round(2 + 96 * wa / (wa + wb))))
        if left_percent is not None:
            require(
                type(left_percent) is int and 25 <= left_percent <= 75,
                "左列宽度应为 25 至 75 的整数或 auto",
            )
            options["leftPercent"] = left_percent
        self.checks["sideBySide"].append([left, right])
        self.plan.setdefault("choices", {})["b-" + str(len(self.blocks))] = "pair"
        self.image(left, **options)
        self.image(right)

    def table(self, n, columns=None):
        table = self.index["table", n]
        block = {"kind": "table", "number": n}
        if columns is not None:
            require(sum(columns) == 100 and min(columns) > 0, "列宽需为正数且总和 100")
            block["columns"] = columns
        self.blocks.append(block)
        self.checks["tableRows"].append(table["rowCount"])

    def cover(self, n, *, wide=None, square=None):
        require(("image", n) in self.index, "封面原图不存在")
        self.plan["cover"] = {
            "number": n,
            "crops": {"wide": wide or {}, "square": square or {}},
        }

    def write(
        self, *, must=(), forbid=(), questions=(), keep_together=(), paragraphs=None
    ):
        require(self.blocks, "没有版块")
        original = [u["number"] for u in self.units if u["kind"] == "table"]
        require(
            original == [r["number"] for r in self.blocks if r["kind"] == "table"],
            "需要按原件顺序保留全部表格",
        )
        self.checks["keepTogether"] = list(
            dict.fromkeys([*self.checks["keepTogether"], *keep_together])
        )
        if paragraphs is not None:
            self.checks["paragraphs"] = list(paragraphs)
        self.checks.update(
            must=list(must), forbid=list(forbid), questions=list(questions)
        )
        # 原始需求优先于方案本身。重新生成版式时，不能把漏图、漏词同时抹出验收清单。
        path = self.folder / "checks.json"
        if path.is_file():
            previous = load(path)
            for name in ("must", "forbid", "bold", "questions", "keepTogether"):
                self.checks[name] = list(
                    dict.fromkeys(previous.get(name, []) + self.checks[name])
                )
            for name in ("placements", "tableRows", "paragraphs"):
                if previous.get(name) is not None:
                    self.checks[name] = previous[name]
            for name in ("sideBySide", "afterText", "qr"):
                if previous.get(name):
                    self.checks[name] = previous[name]
            if "confirmedCredits" in previous:
                self.checks["confirmedCredits"] = previous["confirmedCredits"]
            if previous.get("excerpts"):
                self.checks["excerpts"] = list(
                    dict.fromkeys(
                        previous["excerpts"] + self.checks.get("excerpts", [])
                    )
                )
        put(self.folder / "plan.json", self.plan)
        put(path, self.checks)
