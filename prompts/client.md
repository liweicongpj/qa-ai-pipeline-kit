任务：给 {{req}} 写客户端用例，让脚本真的打开客户端去点、截图、核对（客户端在哪：{{client}}）。

先读：需求和测试点（{{req_dir}}/）、client/cases/ 里已有的用例（走到同一个界面的步骤照抄，不要另找一条路）、client/values.js。

1. 挑测试点：只写**必须看界面才知道**的（按钮点不点得动、显示的数对不对、弹窗和提示、引导走不走得通）。接口就能查清的留给接口用例。先把挑了哪几条、哪些不写和原因列给用户看，用户点头再写
2. 先看再写，不要猜界面上的字：
   {{qa}} client look --query "?…" 打开看一眼；{{qa}} client look C01 走完 C01 现有的步骤再看，--steps 3 只走前 3 步
   它会列出画面上的字、能点的东西、读到的数，并存一张截图，截图要打开看
3. 每条用例一个文件 client/cases/C01-一句话.json：

```json
{
  "title": "这条在测什么（一句话）",
  "points": ["R002 TP-01"],
  "query": "?speed=1",
  "steps": [
    {"do": "goto", "until": "*收钱！*", "tap": ["*点击继续*", "出门钓鱼"], "within": 160, "note": "走新手引导到圈出“收钱”"},
    {"do": "read", "as": "点之前"},
    {"do": "tap", "text": "普通领取"},
    {"do": "check", "why": "点一次就领到", "value": "collects", "since": "点之前", "changed_by": 1}
  ]
}
```

| do | 做什么 | 字段 |
|---|---|---|
| goto | 画面上有哪个就点哪个，直到出现 until | tap（按先后排优先级；只许点有限次写 {"text": "…", "times": 1}）、until、within 秒、idle（多少秒没东西可点就停） |
| tap | 点一下 | text，或 name（没有字的按钮）、at（[0.5, 0.9] 按画面比例）；times 连点几次、gap 间隔秒 |
| drag | 拖 | from、to（按画面比例）、seconds |
| wait | 等 | seconds，或 see + within |
| read | 记下现在的数 | as 起个名字；number：{"提示写的": "领了营业款 +#"} 从屏幕上读数 |
| setup | 造数据 | call、args（window.__qaSetup 里的函数）、note 写清造了什么 |
| shot | 截图 | name |
| check | 检查，**判定只看这个** | why 写该是怎样；see / never（出现 / 不该出现，配 within / for 秒）；或 value + is / at_least / at_most / changed_by / changed_at_least / changed_at_most（和 since 那次比）。右边写数，或引用前面读到的，如 "点之后.提示写的" |

4. 屏幕上的字要写全，会变的部分用 *，要读出来的数用 #
5. client/values.js：window.__qaValues 返回要核对的数（金币、次数……），window.__qaSetup 放造数据的函数。只读、只改测试环境自己的数据；取不到内部的数就只核对屏幕上的字
6. 检查要对着规则写，不能对着现在的画面抄；一条用例至少一个检查，关键操作前后都 read。不要用加速参数测和时间有关的点
7. 走不通时先分清是路线写错还是客户端的问题：“上面盖着”说明点的时候被别的界面挡住了，多半是路线多点了一步。**不许为了通过去改检查**
8. 写完 {{qa}} client run C01 --repeat 3。三遍结果要一样；“时过时不过”的先查清原因
9. 停下来：把报告里没过的步骤和截图给用户看，用户确认是缺陷再 {{qa}} defect new "标题" --req {{req}} 登记。报告里“还没有客户端用例的测试点”也要说清为什么没写
