# 地大北京教务处通知监控

自动盯着中国地质大学（北京）教务处的 7 个栏目，一有新通知就发邮件到手机。跑在 GitHub Actions 上，**电脑关机也照常工作**。

起因很简单：教务处的通知只在官网发布，没人告诉你更新了，等发现时报名往往已经截止。

## 它做什么

- 每 20 分钟抓一次教务处的通知列表页
- 用已读记录比对，只推**真正新增**的条目
- 标题命中「考试 / 选课 / 成绩 / 四六级 / 学籍 / 推免 / 教材」等关键词的，标 ⭐ 提醒
- 同时生成 `feed.xml`，可以用任意 RSS 阅读器订阅

推送效果长这样：

```
教务处通知 · 2 条更新 · 1 条重要

共 2 条新通知

1. ⭐ 2026-12-03 关于2026-2027学年第一学期期末考试安排的通知
   https://jwc.cugb.edu.cn/c/2026-12-03/863658.shtml
2. 2026-12-03 关于开展本学期教学检查工作的通知
   https://jwc.cugb.edu.cn/c/2026-12-03/863543.shtml
```

## 监控范围

站点根地址是 `https://jwc.cugb.edu.cn`，各栏目相对路径如下。

| 栏目 | 路径 |
|---|---|
| 学生专区 | `/xszq/` |
| 教学动态 | `/jxdt/` |
| 学生考试 | `/jxyx/xsks/` |
| 学籍异动 | `/xjgl/xjyd/` |
| 推免工作 | `/xjgl/tmgz/` |
| 学科竞赛 | `/sjcx/xkjs/` |
| 首页要闻 | `/` |

「学生专区」是实际更新最频繁的栏目，其余多为存档性质，一并纳入是为了不漏。

## 怎么工作

整体流程：

```
抓取列表页 → 提取标题/日期/链接 → 与 state.json 比对 → 新条目组装摘要 → 发邮件 → 写回 state.json
```

几个设计上的关键点。

### 标题与日期分开提取

该站用 VSB 建站系统，列表项结构是：

```html
<div class="list_con_main">标题</div>
<div class="list_con_time">日期</div>
```

如果按普通链接抓取，标题会变成「关于…的通知 2026-12-03」。所以内置了一个轻量 DOM 解析器和 CSS 选择器引擎，按 `item`、`title`、`date` 分别精确取值。

### 跨栏目去重

同一篇通知常同时出现在首页和栏目页，按 URL 去重后只推一次。

### 编码自适应

国内高校站点大量使用 GBK/GB2312，程序会自动尝试 UTF-8，失败则回退 GB18030。

### 响应码校验

推送接口常出现 HTTP 200 但响应体里是错误码的情况，比如 PushPlus 返回 `code:903` 表示 token 无效。不校验就会把失败当成功，所以每个通道都检查返回体。

## 自己部署

### 第一步：Fork 本仓库

### 第二步：改 config.json

换学校或加栏目只改 `sources`。每个源长这样：

```json
{
  "name": "学生专区",
  "url": "https://jwc.cugb.edu.cn/xszq/",
  "item": "ul.list_content > li",
  "title": ".list_con_main",
  "date": ".list_con_time",
  "href_include": ["/c/\\d{4}-\\d{2}-\\d{2}/\\d+\\.s?html"],
  "min_title_len": 6
}
```

`item` 是「一条通知的容器」，`title` 和 `date` 是容器内标题、日期元素的选择器。

选择器支持标签名、`.class`、`#id`、`[属性=值]`、后代（空格）、子代（`>`）。

不确定选择器怎么写时，本地跑这个：

```bash
python monitor.py --probe https://jwc.cugb.edu.cn/xszq/
```

它会同时打印「结构化模式命中几条」和「所有链接」，对着调即可。

### 第三步：加 Secrets

仓库 → Settings → Secrets and variables → Actions → New repository secret。

需要三条：

| Name | 值 |
|---|---|
| `JWC_MAIL_USER` | 你的邮箱地址 |
| `JWC_MAIL_PASS` | 16 位授权码 |
| `JWC_MAIL_TO` | 接收通知的邮箱 |

`JWC_MAIL_PASS` 填的是**授权码，不是登录密码**。

获取方式：QQ邮箱网页版 → 设置 → 账号与安全 → 开启 IMAP/SMTP 服务 → 短信验证 → 得到 16 位授权码。

### 第四步：手动跑一次

Actions → `jwc-notify` → Run workflow。

首次运行只建立基线，把现有通知全部记为已读，不会推一堆旧通知。

想单独验证邮件通道，同一个按钮勾上 **test**，会只发一封测试邮件、不做抓取。

## 本地跑（可选）

```bash
python monitor.py                 # 抓一次，有新通知就推
python monitor.py --debug         # 打印命中的每一条，用来调规则
python monitor.py --loop 1800     # 常驻，每 30 分钟一次
python monitor.py --test-notify   # 测试推送通道
python monitor.py --baseline      # 重建基线
python monitor.py --reset         # 清空已读记录
```

本地凭据放在 `config.local.json`，该文件已在 `.gitignore` 中，会自动覆盖 `config.json` 的同名字段。

Windows 计划任务：

```powershell
powershell -ExecutionPolicy Bypass -File .\setup_task.ps1
```

**注意：本地和云端不要同时开。** 两边各有独立的已读记录，同一条通知会推两次。

## 文件说明

| 文件 | 作用 |
|---|---|
| `monitor.py` | 主程序，仅用标准库，无需 pip install |
| `config.json` | 配置，可公开，密钥用 `env:XXX` 引用 |
| `config.local.json` | 本机真实凭据，不入库 |
| `.github/workflows/jwc.yml` | 云端定时任务 |
| `state.json` | 已读记录，由 Actions 自动提交 |
| `feed.xml` | 生成的 RSS |

## 已知限制

**GitHub 的定时任务不精确。** 官方说明是「尽力而为」，实测常延迟 3 到 15 分钟，偶尔跳过一轮。对通知类场景可接受。

**邮件通知依赖手机端。** 邮件是拉取协议，安卓系统冻结 QQ邮箱 App 后台后不会实时提醒。建议同时在微信里开启「QQ邮箱提醒」，走微信自己的推送通道。路径是：微信 → 我 → 设置 → 通用 → 辅助功能。

**列表页只取第一页。** 每页约 9 到 20 条，长期关机再开机会漏掉被挤出第一页的旧通知。

## 使用须知

- 抓取频率 20 分钟一次，单页请求，对站点压力约等于零，请不要改成秒级
- 只访问公开页面，不涉及任何登录态数据
- 本项目仅供个人接收通知使用

## 致谢

站点的列表结构、分页规则、编码特征均来自实际抓包分析。若学校改版导致失效，用 `--probe` 重新确认选择器即可恢复。
