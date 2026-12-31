# super-weixin-mp

让 AI 排版员按公众号工单制作、返修和复核可编辑的推文。仓库提供[锦小橙排版 Skill](skills/jinxiaocheng-typeset/SKILL.md)、[独立审美 Skill](skills/jinxiaocheng-aesthetics/SKILL.md) 和 Python 客户端。使用时需要一个支持对应 MCP 接口的工作台和有效的排版授权。

## 审美复核

从 `get_aesthetics` 读取本号人工补充、最近最多 30 篇已发文章的样式统计和同题材建议。按客户要求选择模板、配色与组件。使用 `render_proof` 看完同一校样的三档手机宽度，再提交 `review_aesthetics`。五项满分 100，至少 85 分且四项硬性核对均通过，才可交付预览。回放始终只读。

## 可以做什么

| 工作 | 交付前怎么查 |
| --- | --- |
| 按 Word、图片、表格和客户原话排版 | 比对来稿段落、数字、图片顺序、旋转方向、署名和指定模板 |
| 按原版转载或处理多轮返修 | 在扩展盲测中追溯获准的同稿原件，检查链接和首尾。正式返修只改指定位置 |
| 预览和复核 | 查看 320、375、390 像素的全篇校样。小字或二维码可按原布局补取高清大图 |
| 有授权时另存副本或修改已接稿件 | 按操作号查回执，重开确认图文和版块。隔离回放不能写入 |

手机校样可检查排版。视频播放、点击跳转和扫码效果仍需在微信里核验。客户端不提供群通知、微信同步或发布功能。

## 首次接入

使用 Python 3.11 或更新版本。先向委托方确认工作台的 HTTPS 根地址，再在本机运行以下命令。示例用仓库外的私有目录保管凭证和稿件。

```sh
cd skills/jinxiaocheng-typeset
umask 077
export JXC_HOME="$HOME/.local/share/jxc-typeset"
mkdir -p "$JXC_HOME"
export JXC_KEY_FILE="$JXC_HOME/client.key"
# 仅首次生成。已有凭证时跳过这一行。
python3 scripts/jxc.py init --key "$JXC_KEY_FILE"
```

只把输出的指纹交给管理员，请管理员在「账号管理 → 排版应用授权」选择一条可复核的工单，先开通隔离回放。原始密钥不得粘贴到聊天、代码或文档中。

```sh
# 将工作台根地址填入环境变量，末尾不带路径。
printf '工作台 HTTPS 根地址 > '
read -r JXC_SITE
export JXC_SITE
python3 scripts/mcp_stdio.py --key "$JXC_KEY_FILE" --check
```

检查结果中的 `mode` 应为 `replay`，`canSave` 应为 `false`，`jobs` 应与授权数量相符。检查只进行握手、读取工具和权限。

## 处理第一单

将 `skills/jinxiaocheng-typeset` 和 `skills/jinxiaocheng-aesthetics` 两个目录一起交给支持 Skill 的客户端。支持远程 MCP 的客户端可按[接口连接说明](skills/jinxiaocheng-typeset/references/mcp.md)配置。需要本机 stdio 配置时运行 `python3 scripts/mcp_stdio.py --key "$JXC_KEY_FILE" --config`，将输出保存在本机。

也可以继续在技能目录用命令行处理。

```sh
printf '授权的需求编号 > '
read -r CODE
WORK=$(mktemp -d "$JXC_HOME/job.XXXXXXXX")
python3 scripts/job.py open --code "$CODE" --dir "$WORK/work" --photos
```

先读工作目录中的 `brief.txt`、`standards.md` 和原件。按[逐单操作](skills/jinxiaocheng-typeset/references/task.md)核对来源、填写检查项、确定排版方案后，再生成校样。

```sh
python3 scripts/job.py proof --dir "$WORK/work" --all-widths
```

打开该目录的 `proof.html` 逐屏核对，同时看 `review.json` 的问题和待确认项。每轮使用新目录，避免覆盖前一轮记录。

## 参考

- [排版及返修经验](skills/jinxiaocheng-typeset/references/decisions.md)
- [MCP 工具和授权范围](skills/jinxiaocheng-typeset/references/mcp.md)
- [HTTP API 与保存回执](skills/jinxiaocheng-typeset/references/api.md)
- PDF 可选用 `pypdf`、`pdftotext` 或 macOS 上可用的 Swift 和 PDFKit。二维码离线核对可用 `Pillow` 和 `zxing-cpp`，或 macOS 的 Swift 和 Core Image。
