# 归汀双人衣帽间

桌面打开「衣帽间」，选中人物换单品，或直接试情侣装。换装自动同步。穿搭册的收藏、经停的登机牌和日历中的合照分开保留。给同一个城市再打包一套时，新建一次行程。活页夹里由本人选择要留在日历的照片和日期。

- 插画风格参考 [Chat Bonbon](https://github.com/wynsyl1014/chat-bonbon/tree/3d447d94639fb82d50ff5ea7054aba961545394d) 的柠檬镇、小鹿喫茶与耳朵软糖。纸偶和换装图层为归汀重新绘制，供个人非商用。未引入第三方运行时、外部图片地址或聊天主题。
- POST /app/wardrobe 复用归汀登录和关系范围。state 读取当前穿搭、搭配册和目录。trips 只取选票所需摘要。wear、save、remove、pack 携带 rev、nonce、body。打包还须匹配 travel_rev，建票、写入两人快照与去重记录共用日历事务。换装和取下收藏均不会改动已打包的行程。
- API、Codex 在普通会话中都能使用 guiting_wardrobe。look 只提供当前两人的穿搭和单品目录，dress 根据用户当轮换装要求进行搭配。聊天工具没有打包、读取收藏、旅行照片或删除收藏的操作。衣帽间没有主动任务。
- 旧票据保留原标签。新版 v1 的 items 顺序固定为 wear、hat、scarf。归档键不可复用。旅行照片贴入日历时，travel_looks 按关系和拼贴 ID 独立保留快照。journal_paper 在相纸上合成，原图不变。删除日历照片时一并移除其快照。
- 改动图层时，保留已发布 ID 的形状和定位。用前端 scripts/wardrobe-stamps.cjs 从本地 SVG 生成日历用的透明图集和索引。需设置 GUITING_BACKEND_ROOT 指向后端仓库并安装 Playwright Chromium。运行 python -m unittest backend.tests.test_web_wardrobe 和前端的 design-preview/wardrobe.integration.test.cjs 验证。
