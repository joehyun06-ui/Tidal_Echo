"""Offline menu comparison. Run as python -m backend.tests.benchmark_project_menu.
Uses the optional tiktoken o200k_base cache. Never contacts a model or invokes a plugin.
The two recorded selections are a single review sample, not a model accuracy estimate.
"""
import asyncio
from contextlib import nullcontext
import hashlib
import json
import random
import statistics
import time
from unittest.mock import patch

from backend.web_mcp_chat import Context, LOADER, packed

descriptions=[
 ('去掉完全相同的行，按原始顺序保留第一条。','列表里有几十条相同的单词，只留首次出现的那条。'),
 ('比较两个文档，标出版本间改动的行。','改稿时那一段删掉了，我想知道前后差在哪。'),
 ('统计逐行词频，按出现次数降序排列。','这本书出现最多的术语是哪些？'),
 ('把 UTF-8 逗号分隔值转成 Excel 文件。','把导出的 csv 存成能直接交给老师的 xlsx。'),
 ('提取 PDF 页内的文字，保持每页顺序。','把论文一页一页的正文拿出来。'),
 ('根据已有的 Markdown 创建 Word 文档。','将这篇 md 报告交付为可编辑的 docx。'),
 ('生成带有图例的折线趋势图。','想看这学期每周练习成绩的走势。'),
 ('把给定文本分别译成要求的目标语言。','把这组例句换成意大利语。')]

REVIEWED = (
    "c08384 c99600 9a8ca0 706d25 51903d b0128b 52b21a c06d2d",
    "6c5b72 3b8597 d1dfb9 ac8431 8cc803 aa7fb3 d24d88 d5640f",
)


def inventory(short):
    rng = random.Random(715 + int(short))
    order = list(range(len(descriptions)))
    rng.shuffle(order)
    catalog = {}
    for i in order:
        alias = 'mcp_' + hashlib.sha256(('scope' + str(short) + str(i)).encode()).hexdigest()[:24]
        schema = {'type': 'object', 'properties': {
            'source': {'type': 'string', 'description': '要处理的文件编号'},
            'options': {'type': 'string', 'description': '自选参数'}},
            'required': ['source'], 'additionalProperties': False}
        catalog[alias] = dict(plugin={'name':'学习资料'}, project_grant=alias,
                              tool=dict(name='operation_' + str(rng.randrange(5000)),
                                        description=descriptions[i][0], inputSchema=schema))
    return catalog


class ReadOnly:
    def db(self):
        return nullcontext()

    def current(self, *_):
        return True


async def compare():
    import tiktoken
    enc = tiktoken.get_encoding("o200k_base")
    for short in (False, True):
        catalog = inventory(short)
        menu = packed(Context(ReadOnly(), "a", 1, catalog, short=short).external())
        elapsed, hits, sizes = [], 0, []
        with patch("backend.project_capabilities.chat", new=lambda *_: (catalog, short)):
            for i, prefix in enumerate(REVIEWED[short].split()):
                alias, = [k for k in catalog if k.startswith("mcp_" + prefix)]
                assert alias in menu
                for _ in range(200):
                    ctx = Context(ReadOnly(), "a", 1, catalog, short=short)
                    start = time.perf_counter_ns()
                    full = ctx.external()
                    if short:
                        result = await ctx.invoke(LOADER, {"name": alias})
                        spec = json.loads(result)["tool"]
                    else:
                        spec = next(tool for tool in full if tool["name"] == alias)
                    packed(spec)
                    elapsed.append((time.perf_counter_ns()-start)/1e6)
                hits += spec["description"].endswith(descriptions[i][0])
                sizes.append(len(enc.encode(packed(spec))))
        print("short" if short else "full", "initial tokens",len(enc.encode(menu)),
              "recorded selections",hits,"/",len(descriptions),
              "median schema tokens",statistics.median(sizes),
              "median local menu + schema ms",round(statistics.median(elapsed),4))


if __name__ == "__main__":
    asyncio.run(compare())
