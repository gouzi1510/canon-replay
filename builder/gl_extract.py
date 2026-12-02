# -*- coding: utf-8 -*-
"""把一部 TXT 按「NNN：标题」切章，落成 txt/cNNN.txt。

同时生成 txt/index.txt（序号 / 标题 / 字数），方便后面按卷打包。
用法：python gl_extract.py <源文件.txt> <输出目录>
"""
import os
import re
import sys

SRC = sys.argv[1] if len(sys.argv) > 1 else "source.txt"
OUT = sys.argv[2] if len(sys.argv) > 2 else "txt"
os.makedirs(OUT, exist_ok=True)

CH = re.compile(r"^\s*(\d{3,4})[：:](.+?)\s*$")

lines = open(SRC, encoding="utf-8", errors="ignore").read().split("\n")
heads = []
for i, l in enumerate(lines):
    m = CH.match(l)
    if m:
        heads.append((i, int(m.group(1)), m.group(2).strip()))

index = []
for n, (i, num, title) in enumerate(heads):
    j = heads[n + 1][0] if n + 1 < len(heads) else len(lines)
    body = "\n".join(lines[i:j])
    body = re.sub(r"^-{6,}\s*$", "", body, flags=re.M)
    body = re.sub(r"\(本章完\)", "", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    fn = os.path.join(OUT, "c%03d.txt" % num)
    with open(fn, "w", encoding="utf-8") as f:
        f.write("%d：%s\n\n%s" % (num, title, body))
    index.append((num, title, len(body)))

with open(os.path.join(OUT, "index.txt"), "w", encoding="utf-8") as f:
    for num, title, ln in index:
        f.write("%03d\t%5d\t%s\n" % (num, ln, title))

print("章节数 %d，总字数 %d" % (len(index), sum(x[2] for x in index)))
print("首章：%s ｜ 末章：%s" % (index[0][1], index[-1][1]))
