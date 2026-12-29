# 文具盒 · 归汀聊天

Required Notice: pencil-case — hand-built drawing skills by 盏 & North. https://github.com/Qizhan7/pencil-case

画笔改编自 [pencil-case 的这次提交](https://github.com/Qizhan7/pencil-case/tree/9bb75d1bdcd2b3f62edc804d751ac53f43c6c85d) 中的
`crayon/crayon_lib.py` 和 `penwash/penwash_lib.py`。版权归 Sienna Qi（戚盏）所有。
使用和分发遵循 [PolyForm Noncommercial 1.0.0](LICENSE)，请保留原许可及署名。

## 如何使用

在归汀日常聊天中，可以说「给我画一张小船的钢笔淡彩」或「画一只收信的兔子，蜡笔和钢笔淡彩各一张」。
支持看图的模型也能根据用户随消息发来的照片重新构图。旧 Codex 窗口需已启用本窗工具。

API 的工具名为 `guiting_draw`，Codex 通过当前窗口的插件入口调用它。
`style` 可选 `crayon`、`penwash` 或 `both`。模型按从后往前的顺序组合物件、曲线、
排线、色面及题字。`backend/pencil_scene.py` 定义了坐标、笔触和用量限制。

## 实现和验证

归汀沿用原作的蜡笔颗粒、抖线、排线和手写字处理，改用 Pillow 绘制局部蒙版，
并复用归汀已有的霞鹜文楷字体。画面和物件由归汀代码绘制。此版本只输出静态图片。
绘画子进程只接收经校验的图层描述、画法及随机种子。它不接收照片路径、凭据或模型生成的脚本。

成图按会话、消息、生成任务和画法暂存，最终回复提交时再发布到原有的鉴权附件目录。
两种画法同时请求时一起交付。中断、静音或重复回调不会额外添加图片。

从仓库根目录执行 `python -m unittest backend.tests.test_pencil_case` 可验证两种聊天方式及绘制流程。
生产启动时用临时月牙和汉字检查两种画笔，日志中的 `pencil_case status=ready` 表示检查通过。
自检不创建聊天、保存图片或调用模型。
