# 归汀 · 经停 v1

桌面、API 和 Codex 共用一份关系范围内的记录。后端使用现有手帐数据库，首次访问时按需建表。没有独立账号、推送、自唤醒、公开照片 URL 或外部付费资料生成。所有个人数据操作经归汀原登录客户端以 JSON POST 请求 `/app/stopover`，不接受查询参数。前端与聊天工具不能指定其他关系。

## 旅行与聊天

- `op=state` 返回 `state.rev`、登机牌 `checkins`、星星 `wishes`、随记、图片元数据、共享记录和留言。编号属于本关系记录。`op=pic` 带照片编号 `id`，单独读取其 JPEG。相册按解码后重新编码的图片内容去重，同一关系限制 128 MiB。撤回共享后工具不能再次读取该共享，之前已经交给模型的内容不会被追溯删除。
- 归汀的普通会话通过 `guiting_stopover` 调用，API 与 Codex 采用同一份定义。先 look，再 read 城市资料或 view 共享条目。wish 只写蓝星，recommend 递来景点或当地菜，comment 留言，recipe 存入现有厨房。当整张票被递出时，共享范围固定为当下已有照片与随记的编号。其他票、后续添加的页面、未共享的图片均不在读取范围内。图片只作为本次调用的图像输入。
- `op=catalogue` 与 `op=page` 分别提供城市索引和单城的长卷。原始资料、版权及改编说明在 [stopover_data/LICENSE.txt](stopover_data/LICENSE.txt)。所有资料分组存放，内存中最多保留两组。厨房只导入经确认的虚拟菜谱，重复导入同一道城市美食会返回现有菜名，不触发采购或开火。

## 一起打包

衣帽间在同一已登录页面中取得目标登机牌的整数编号和刚读取的版本号后，可调用以下接口。所有写入都带一个 32 位小写十六进制随机操作号。发生网络超时时用相同参数和操作号重试。若收到 changed，先重新加载核对。

```js
const pair = {
  version: 1,
  me:      {avatar: 'deer', items: ['coat_12','boots_4'], label: '米色大衣'},
  partner: {avatar: 'bear', items: ['scarf_21'], label: '格纹围巾'}
}
const packed = await window.GuitingStopover.pack(tripId, rev, pair, packNonce)
```

`POST trip/{id}/pack` 是内部操作名。每张票只能打包一次。服装和人物编号是 1 至 64 位字母数字、连字符或下划线，每人 1 至 10 件，显示名最多 16 字。请使用不可变版本的素材编号。衣帽间以后更换当前服装不改变历史票。当前票面只显示两个人的穿搭名称，人物图层留给衣帽间接入。

## 旅行结束

```js
const printed = await window.GuitingStopover.calendar(tripId, packed.rev, {
  version: 1, day: '2026-12-21', photo_id: photoId
}, printNonce)
```

已有其他写入时，必须先重新取得最新 rev。只接受本次行程的照片，day 必须在已填写的旅行日期范围内。内部操作 `POST trip/{id}/calendar` 在同一事务中写照片、城市与穿搭便签、印制记录。照片只能印一次，日历可独立移动和删除。已打包时，`photo.print.outfits` 保存当时的双人快照。用户也可在活页夹的照片页自行挑选日期并贴入日历。

两个接口的底层信封均为 `{op:"change", method:"POST", path, body, rev, nonce}`。仅使用归汀当前认证客户端，禁止把密钥传给子页面。
