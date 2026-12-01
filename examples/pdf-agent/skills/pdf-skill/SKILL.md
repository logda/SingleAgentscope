---
name: pdf-skill
description: PDF 技能。当用户要提取 PDF 文本、查看页数或指定页范围内容时使用。
---
# PDF Skill

使用 `execute_python_code` 工具执行以下代码（镜像内已安装 `pdfplumber`，完整脚本见 `scripts/extract_text.py`）。
先把 `path` 换成用户的 PDF 路径（容器内文件一般位于 `/app/workspace/`），按需调整页范围：

```python
import pdfplumber

path = "/app/workspace/example.pdf"
start, end = 1, None  # 1 起始；None 表示到末页

with pdfplumber.open(path) as pdf:
    total = len(pdf.pages)
    end = end or total
    print(f"总页数: {total}")
    for i in range(start - 1, min(end, total)):
        text = pdf.pages[i].extract_text() or ""
        print(f"--- 第 {i + 1} 页 ---\n{text}")
```

把输出整理后告诉用户，不要臆造 PDF 中不存在的内容。
