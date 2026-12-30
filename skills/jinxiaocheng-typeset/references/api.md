# 锦小橙排版接口 v1

用 Python 3.11 或更新版本，脚本只依赖标准库。下面的命令从本技能根目录运行。凭证和客户工作目录放到接入包外，按项目分别保管。

## 接入和授权

1. 由排版员在自己的设备上执行 `python3 scripts/jxc.py init --key ../client.key`。把终端输出的 64 位指纹交管理员。原始凭证只保留在本机。
2. 管理员进入「账号管理 → 排版应用授权 → 新增授权」，选制作账号、工单范围、时限与模式。核对数量、公众号与工单编号后签发。任务结束后可在相同入口撤销。
3. 设置 `JXC_SITE` 为受信任的工作台 HTTPS 根地址，不含登录路径和查询串。核对身份和清单。

```sh
python3 scripts/jxc.py me --key ../client.key
python3 scripts/jxc.py list --key ../client.key --out ../jobs.json
```

| 模式 | 能做的事 |
| --- | --- |
| `blind` | 仅 MCP 指定工单盲测。用 `job.py` 或直接连 MCP。禁止通用 HTTP、历史成稿、原向导和写入 |
| `replay` | 隔离回放，读取授权范围内的原话、来件及样式。试排和重开都不落稿。勾选全部历史时仅授权签发时有权限的工单，后来的新单不会自动加入 |
| `copy` | 每个应用对每单有一个固定的新稿号。只在首次保存时新建，后续修订仍沿用该副本。重新签发应用会分配新的目标，请勿用重签代替断线重试 |
| `edit` | 原稿修订，仅限制作账号已接、仍在处理且有编辑权限的稿。局部修订用 `patch`，内部群单在工具明确提供时可用 `reflow` 整篇重排。遇到转派、完结或版本变化停止 |

## 一单一目录

设置 `CODE` 为清单里的需求编号，例如 `XQ-0123456789`。支持完整的 32 位 `ticketId`。以下示例使用同一目录，下一轮改稿请另开目录。

```sh
python3 scripts/workspace.py open --code "$CODE" --dir ../case-a --key ../client.key
```

- 阅读 `request.json` 中的原话、细节、附件和发送时间。`styles.json` 包含通用标准 `common`、本号标准 `standard`、字号、固定头尾和在架模板。`canvas.json` 是当前授权目标的实际状态。
- 只有一份 Word 时会自动解析。多份来稿、纯文本、仅有图片或同篇返修时，可以给 `open` 加 `--source ../source-choice.json`。选择格式见下文。接口能下载原始文件，旧 Word 有转换副本时，解析以可用的 DOCX 为准。
- `plan.json` 只是初始清单，先核对并编辑它。当前目标已有画布时默认进行局部修订。没有自动生成计划时，从 `context.json` 的 `bound` 抄入三个版本字段并补全计划。
- `trial` 返回 `reviewId`，同时保存校样、逐段差异和服务端回执。先读 `proof.html` 并与原件及补充逐条对照。回放到此为止。

```sh
python3 scripts/workspace.py trial --dir ../case-a --key ../client.key
```

只有已获授权的真实制作才进行下一步。`TARGET` 从 `context.json` 的 `target` 取，`REVIEW` 取本轮 `reviewId`。有差异时 `NOTE` 写明已逐项核实的原因。不能把尚未搞清楚的漏图当作允许的差异。

```sh
python3 scripts/workspace.py save --dir ../case-a --key ../client.key --target "$TARGET" --reviewed "$REVIEW" --note "$NOTE"
python3 scripts/workspace.py verify --dir ../case-a --key ../client.key
```

提交前脚本将原请求写入 `operation.json`。断线后保留这个文件，原样重试同一命令。`receipt.json` 是保存回执，`reopened.html` 由正式原生画布重新导出。编辑和预览地址是工作台站内路径，需要有权的工作台用户登录查看。成功保存不会发送消息、同步微信或改变工单状态。

## HTTP 约定

接口根路径为 `/_local/workbench/ai/typeset/v1/`。HTTP 客户端用 `Authorization: Bearer <应用凭证>`。不要把凭证放到查询参数或网页。使用 JSON 对象作为 POST 请求体，最大 4 MiB。响应为 `{"code":0,"data":…}`，原件下载返回二进制。示例客户端已取出 `data`。

`J` 代表 `jobs/{ticketId}`，取自本次清单。不要用显示编号或推文编号拼接请求。

| 方法和路径 | 用法 |
| --- | --- |
| `GET me` | 制作账号、应用标识及到期时间 |
| `GET jobs` | 每页至多 50 单，下一页用 `?cursor=上一页的next`，为空即结束。脚本 `list` 自动翻页 |
| `GET J` | 核对 `postId / number / accountId / ticketRevision / detail / sources / attachments` |
| `GET J/attachments/{id}` | 本单原件。命令行加 `--out` 写到新文件 |
| `GET J/styles` | 本号标准与在架样刊。选择 `id` 和 `revision`，另记对外显示的 `version` |
| `GET J/public-styles`、`GET J/frame-sources` | 仅用于回放。前者是已上架参考样式，后者是原话明确指定且制作人有权限的号头尾 |
| `POST J/recommendations` | `{"column":"典型案例"}`。按原话指定栏目查本号最近至多三条正式记录。回放以该单最后变更的中国日期为上限，台账信息不保证外链至今仍可访问 |
| `POST J/parse` | 请求体直接传来稿选择对象。结果包含 `units / originalHash / warnings`，可核对已发表同号同文时提供 `archive` 图位线索 |
| `GET J/canvas` | `exists / id / revision / ticketRevision / nativeStamp`。已有画布还返回 `parts / html / images / tables / digest` 等 |
| `POST J/preview` | `{"plan":计划,"includeMedia":true}`。回放可加 `"roundTrip":true`，仅进行只读 JSON 转换、解码和原生重导 |
| `POST J/save` | 提交同一 `plan`、服务端 `previewId` 和唯一 `requestId`。若有改段或未用图片，核实原因后带回完整原样 `acknowledge=checks`。`repeated=true` 表示已保存操作的回执 |
| `POST J/render` | `{"includeMedia":true}`。从正式保存的画布重新导出。预览图仅供核图，原始图片及实际取景单独保存 |

原始接口调用示例为 `python3 scripts/jxc.py "jobs/$TICKET/parse" --key ../client.key --json ../source-choice.json --out ../parsed.json`。不要分享含工单正文、素材、回执或凭证的工作目录。

## 原件和内容块

来稿选择对象可以是 `{"word":"本单附件id"}`、`{"text":"第一段\n第二段"}`，或只传 `{"images":["本单图片id"]}`。Word 或文字可以搭配 `images` 追加照片。仅同稿已获授权的前序单可通过 `fromTicket` 借用 Word，前序单的每张照片用 `{"ticketId":"完整前单编号","id":"图片id"}` 放到 `images`。标注截图不能作为生产图片。只有历史回放可使用 `{"original":true}` 获取保留的向导来稿，注意 `warnings`，不能据此断言历史原件从未修改。

下面是排版计划的结构示例。假设原件有三段文字和两张照片。实际运行前替换原件编号和三个版本字段，使用原文中真实存在的强调词。

```json
{
  "mode":"compose",
  "ticketRevision":4,
  "revision":0,
  "nativeStamp":"",
  "source":{"word":"替换为附件id"},
  "title":"【AI 复排】示例活动",
  "templateId":"plain",
  "frames":"off",
  "accent":"#175c84",
  "blocks":[
    {"kind":"main","number":1,"align":"center","weight":700},
    {"kind":"body","number":2,"bold":["原文中的重点"]},
    {"kind":"image","number":1},
    {"kind":"image","number":2},
    {"kind":"source","number":3,"fontSize":14,"align":"right"}
  ],
  "choices":{"b-2":"pair"},
  "cover":{"number":1,"crops":{"wide":{"y":35},"square":{"x":55}}}
}
```

- 文字、照片和表格按各自的 `units[].number` 从 1 起算。`b-2` 用的是 `blocks` 中从 0 开始的索引。客户没有指定并排时，先检查照片主体和宽高比。
- `templateId` 设为本号在架样刊的真实编号时一并传 `templateRevision`。`plain` 为基础画布。`frames` 可选 `account` 或 `off`。`frameParts` 取 `head / tail / both`。试排已出现的历史片尾行可按整行传 `omitFrameLines`，装饰图可按本次预览中的素材摘要传 `omitArt`。不能移除客户图，匹配失败应重查。
- 回放时用 `reference=style` 只借公开样式。原话明确指定参考号首尾才可用 `reference=styleAndFrames`。无来源绑定的公开模板可用 `reference=style` 配合 `frameAccount` 及 `frames=account`，编号从 `frame-sources` 选择。禁止把参考号当成接单号。
- 文字块种类可选 `main / heading / subheading / lead / body / caption / source / subtitle / quote`。原段用 `number`，改写用 `text`，二选一。可以传 `bold` 数组、`colors` 词句到色值的映射、`fontSize` 12–26、`weight` 400/500/600/700、`align`、`color`、`background` 和 `space` 0–60。颜色用六位十六进制。小标题可用 `icon` 精确引用原图。
- 图片块用 `kind=image`、`number`，宽度字段 `width` 是 5–100 的整数百分比。连续两张通栏图可以选 `pair`。分隔线为 `kind=divider`。表格块用 `kind=table` 和 `number`，`columns` 为各列宽度数组，合计 100。保留所有原表及其顺序。
- 要加入本号推荐时，在计划中填 `column`，在文字块中给出 `article` 及 `text`，逐字使用返回的文章编号和标题。服务器回查栏目并绑定链接，预览里用 `data-original-url` 核对。
- `cover.number` 为原图序号，可单独指定 `crops.wide` 与 `crops.square`。两者的 `x/y` 为 0–100，`zoom` 为 1–4。封面不自动出现在标题下方。
- 试排后核对 `checks.changedParagraphs` 和 `checks.missingImages`。只用作封面的照片也会列为正文未用。`placements` 对应实际导出的原件图位序号，`sourceImages` 数图位，`distinctSourceImages` 数不同文件。模板自带装饰不计为客户图。检查 `mediaIssues` 和 `unavailableMedia` 后再判断是否需要补件。

- 新增的 `textIndent` 为正文或导语的首行缩进像素，整数 0–64。`keepTogether` 是当前块内短语数组，每段最多 24 组，每个不超过 48 字。它允许在粗体内部保护数字与单位，过长时会安全换行，仍需读实测行数。
- `image.align` 支持 left、center、right。选用 `choices={"b-2":"pair"}` 后可在第一个图片块给 `leftPercent` 整数 25–75。也兼容给两张图片各填互补的 `width`。不要同时指定单图对齐。双图图注单独放一段。整篇试排出现待配图会停止。

## 原稿整篇换版

仅限当前工具清单中明确列出 `reflow` 的内部群单。使用最新 `read_canvas` 的工单版本、稿件版本和画布时间，按完整 `compose` 提供原件、题名、模板和全部图文块，模式填 `reflow`。默认沿用封面和发布设置。样刊的 `outsideTail` 代表独立置于框外、账号片尾前的连续末尾正文段数。保存仍需本轮同一计划的真实试排回执，遇到新补件或版本冲突要重新核对。

## 素材选择与套用

先从 MCP 的 `search_materials` 取在架素材的 `materialId` 和 `materialRevision`。在 `compose`、`patch` 或有权限的 `reflow` 计划中，可选填 `materials`，最多 12 处。以下编号仅作结构示意。

```json
{
  "mode": "patch",
  "ticketRevision": 4,
  "revision": 2,
  "nativeStamp": "当前回读值",
  "materials": [{"part":"b-2","materialId":123,"materialRevision":1}]
}
```

按 `read_canvas` 或 `inspect_layout` 中的版块编号定位。组合照片只填第一处，按 `photoGroups` 选择同层实际可用张数。不得传素材 HTML、图链、底层字段或未授权的快照。应用后看 `appliedMaterials` 和新校样，原图、文字或链接发生非预期变化时停止。遇到素材改版或下架重新检索，稿件更新则重新读取画布。

## 局部返修

从 `canvas` 取三个版本字段和目标 `parts`。纯改字使用 `mode=patch` 和 `replace=[{"old":"完整且唯一的原句","new":"新句"}]`，不传 `source`。改图时通过原件选择对象提供候选图。下例只换双图中的第二张，实际编号和原图地址取本次画布。

```json
{
  "mode":"patch",
  "revision":2,
  "nativeStamp":"回读值",
  "ticketRevision":4,
  "source":{"images":["本单新照片id"]},
  "photos":[{"part":"b-3","slot":2,"expected":"当前 parts 对应 images 的第二项","number":1}]
}
```

`slot` 从 1 开始。互换时一次提交两项。只换封面时给出 `source` 和 `cover` 即可。组件微调可传 `styles`，例如 `{"b-4":{"fontSize":17,"lineHeight":1.8}}`，须与实际版块角色相符。文字槽或图片定位不唯一时停止，不尝试全篇替换。

## 出错时

| 情况 | 处置 |
| --- | --- |
| 401、403、404 | 检查到期时间、授权清单、制作账号、接单状态及图片用途。禁止改用管理员会话代替 |
| 409 | 工单、画布、模板、客户补充或回执发生变化。先回读确认是否已保存，按实际最新版本重新试排。服务重启可能使未提交的试排签名失效 |
| 422 | 重新核对原件图位、文字角色、表格或推荐地址。不要换成截图蒙混通过 |
| 429、502、503、504、断线 | 示例客户端最多四次尝试。同一 `requestId` 只能提交完全相同的请求体。仍不明确时先读 `canvas` 和本地保存请求，不得盲目新建 |
| 已保存但重开不一致 | 保留回执，复核目标编号和并发修改。不要自动重复保存或报告验收完成 |

## 按批准的范围连续回放

将每单经核对的完整 `plan` 对象分别保存到空目录 `../plans`，以完整的 `ticketId.json` 命名。每一份都是该轮最终的完整方案。不要把后来改过的稿件当作同一篇前几轮的输入。

```sh
python3 scripts/replay.py --plans ../plans --dir ../results --key ../replay.key
```

工具只接受 `replay` 凭证，按篇和轮次串行请求。每单的 `proof.html` 与 `check.json` 独立保存。相同凭证、同一版原件与相同方案可使用原目录续跑。要独立复测，须使用新目录。查看 `report.json` 的授权总量、已计划数、未覆盖编号、错误和原单变化；部分回放不表示已经覆盖全量。返回成功只说明技术核对通过，仍须对照原始需求看校样。
