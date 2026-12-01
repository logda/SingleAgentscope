"""提取 PDF 文本。

用法：python scripts/extract_text.py <pdf路径> [起始页=1] [结束页=末页]
"""

import sys

import pdfplumber


def main() -> None:
    if len(sys.argv) < 2:
        print("用法: extract_text.py <pdf路径> [起始页=1] [结束页=末页]")
        sys.exit(1)
    path = sys.argv[1]
    start = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    end = int(sys.argv[3]) if len(sys.argv) > 3 else None

    with pdfplumber.open(path) as pdf:
        total = len(pdf.pages)
        for i in range(start - 1, min(end or total, total)):
            text = pdf.pages[i].extract_text() or ""
            print(f"--- 第 {i + 1} 页 ---\n{text}")


if __name__ == "__main__":
    main()
