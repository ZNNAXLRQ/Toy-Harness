"""Standalone read-only HTML view for a recorded file change."""

from html import escape
from typing import Any


def render_file_diff(change: dict[str, Any]) -> str:
    path = escape(change["file_path"])
    rows = []
    signs = {"removed": "−", "added": "+", "context": ""}
    endings = {"none": "无行尾换行", "CRLF": "CRLF", "CR": "CR"}
    for row in change["rows"]:
        kind = row["kind"]
        if kind == "gap":
            rows.append('<tr class="gap"><td colspan="4">⋯ 省略未变更行</td></tr>')
            continue
        text = escape(row["text"])
        if row["clipped"]:
            text += "…"
        end_note = endings.get(row["ending"], "")
        ending = f'<span class="ending">{end_note}</span>' if end_note else ""
        rows.append(
            f'<tr class="{kind}"><td class="line">{row["old_line"] or ""}</td>'
            f'<td class="line">{row["new_line"] or ""}</td>'
            f'<td class="sign">{signs[kind]}</td>'
            f'<td class="code"><code>{text}</code>{ending}</td></tr>'
        )

    table = ""
    if rows:
        table = ('<div class="diff"><table aria-label="文件内容差异">'
                 '<thead><tr><th scope="col">修改前</th><th scope="col">修改后</th>'
                 '<th scope="col">标记</th><th scope="col">文件内容</th></tr></thead>'
                 f'<tbody>{"".join(rows)}</tbody></table></div>')
    notes = ""
    if change["status"] == "unavailable":
        reason = {
            "too_large": "文件超过预览上限",
            "not_text": "文件包含非 UTF-8 文本",
            "redacted": "脱敏后无法保留原有行号",
        }[change["reason"]]
        notes = f'<p class="notice">{reason}，无法逐行显示差异。</p>'
    elif change["truncated"]:
        notes = '<p class="notice">只显示部分差异，行数统计涵盖整次修改。</p>'
    elif not rows:
        detail = "新建了一个空文件。" if change["operation"] == "create" else "文件内容没有变化。"
        notes = f'<p class="notice">{detail}</p>'

    legend = ""
    if change["status"] != "unavailable":
        legend = (f'<div class="legend"><span class="added">+ {change["added"]} 行新增</span>'
                  f'<span class="removed">− {change["removed"]} 行删除</span></div>')
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{path} · 文件变更</title>
<style>
* {{ box-sizing: border-box }}
body {{ margin: 0; background: #f4f6f8; color: #182230; font: 15px/1.55 system-ui, sans-serif }}
main {{ max-width: 1100px; margin: 8vh auto; padding: 0 20px }}
.panel {{ background: #fff; border: 1px solid #dce2e8; border-radius: 14px; overflow: hidden }}
header {{ padding: 24px; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 16px }}
.label {{ margin: 0 0 3px; color: #4e5d70; font-size: 13px }}
h1 {{ margin: 0; font: 600 24px/1.3 ui-monospace, Consolas, monospace; overflow-wrap: anywhere }}
.legend {{ display: flex; flex-wrap: wrap; gap: 8px }}
.legend span {{ border-radius: 6px; display: inline-block; padding: 4px 10px; font-weight: 600 }}
.added {{ background: #e3f8e9; color: #124626 }}
.removed {{ background: #ffebeb; color: #6f1f23 }}
.diff {{ overflow-x: auto; border-top: 1px solid #dce2e8 }}
table {{ border-collapse: collapse; width: 100%; min-width: 440px; text-align: left }}
th {{ padding: 8px 12px; background: #f7f9fc; color: #425269; font-size: 13px; white-space: nowrap }}
td {{ border-top: 1px solid #18223010; padding: 5px 12px; vertical-align: top }}
.line, .sign {{ text-align: right; width: 1%; font: 13px/1.55 ui-monospace, Consolas, monospace }}
.sign {{ text-align: center; font-weight: 700 }}
.code code {{ white-space: pre; tab-size: 4; font: 14px/1.45 ui-monospace, Consolas, monospace }}
.ending {{ display: inline-block; margin-left: 10px; color: #4e5d70; font-size: 11px }}
.gap td {{ background: #f5f7f9; color: #4e5d70; padding-left: 18px }}
.notice {{ margin: 0; padding: 14px 24px; border-top: 1px solid #dce2e8; color: #4e5d70 }}
@media (max-width: 520px) {{ main {{ margin: 24px auto; padding: 0 12px }} header {{ padding: 16px }} }}
</style></head><body>
<main><section class="panel">
<header><div><p class="label">文件变更</p><h1>{path}</h1></div>{legend}</header>
{table}{notes}</section></main>
</body></html>"""
