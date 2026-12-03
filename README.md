# 纪念日与生日多渠道推送助手（飞牛OS / Docker / VPS 通用）

专为家庭 NAS（如**飞牛OS fnOS**）或轻量 VPS 设计的纪念日、生日与倒计时自动推送工具。

## 功能特性

- **双历法支持**：同时支持**公历（Solar）**与**农历（Lunar）**（基于 `lunar-python`，自动处理农历大小月回退与闰月）。
- **多渠道推送**：原生支持 **WxPusher（微信）**、**SMTP 邮件**、**iOS Bark**、**QQ 机器人**（QQ 开放平台官方机器人，或 NapCatQQ / Lagrange 这类 OneBot v11 实现）和**微信测试号**（公众号模板消息），支持为单个事件指定推送渠道。
- **提前提醒与里程碑**：支持每个事件独立配置 `remind_days`（如提前 `7, 3, 1, 0` 天），支持恋爱/结婚纪念日的 `milestone_days`（如 `100, 520, 1000` 天）与累计天数计算。
- **防重复推送**：通过 `data/sent_history.json` 记录已推送事件，容器重启不会重复刷屏。
- **无需公网 IPv4**：纯主动出站推送，在没有公网 IPv4 的家用飞牛OS NAS 上也能直接稳定运行。

---

## 一、 获取推送渠道配置

### 1. WxPusher（微信推送）
1. 打开 [WxPusher 管理后台](https://wxpusher.zjiecode.com/admin/) 微信扫码登录，新建一个应用，获取 **`appToken`**（`AT_xxx`）。
2. 在「应用管理 -> 关注二维码」让需要接收提醒的人微信扫码关注。
3. 在「用户管理」中复制对应的 **`UID`**（`UID_xxx`），填入 `config.yaml` 的 `uids` 列表。

### 2. iOS Bark
1. 在 iPhone App Store 下载 **Bark**。
2. 打开 App 首页，复制你的专属 **`Key`**，填入 `config.yaml` 的 `device_keys` 列表（支持多个设备）。

### 3. 邮件（SMTP，以 QQ 邮箱为例）
1. 登录网页版 QQ 邮箱 -> **设置 -> 账户**，开启 **POP3/SMTP 服务** 并生成 **授权码**。
2. `smtp_host` 填 `smtp.qq.com`，`smtp_port` 填 `465`，`use_ssl: true`，`password` 填刚刚生成的**授权码**（不是 QQ 密码）。

### 4. QQ 官方机器人（QQ 开放平台）
AppID、AppSecret 和事件订阅都在 [QQ 开放平台](https://q.qq.com) 你的机器人的「开发设置」里，接入方式保持 **WebSocket**。它的接收人不是 QQ 号而是 openid，只能从机器人收到的事件里获得，所以用“绑定码”来认人：

1. 在管理页“推送设置 → QQ 官方机器人”里填入 **AppID** 和 **AppSecret**，打开“启用”，点“保存设置”。“连接状态”应变为“已连接”；如果显示连接失败，页面会给出开放平台返回的原因。
2. 点“生成绑定码”，用 QQ 把这串码发给机器人：私聊发给它，就把提醒绑定到这个 QQ；在群里 @它 发送，就把提醒绑定到这个群。
3. 机器人回一句“绑定成功”，管理页会自动把接收人填好。绑定码 10 分钟内有效、只能用一次；要再绑一个账号或群，重新生成一个。

「开发设置 → 事件回调」里需要有 `C2C_MESSAGE_CREATE`（私聊消息）和 `GROUP_AT_MESSAGE_CREATE`（群内 @机器人）这类事件，否则机器人收不到绑定码。不带绑定码的消息不会改变接收人，机器人最多回一句使用说明（可以在页面上关掉“提示回复”）。机器人收到过消息的账号会记在数据目录的 `qq_official_contacts.json` 里，不靠绑定码也能在页面上手动把它们设为接收人。

程序每天定时发出的是“主动消息”，受开放平台的频率限制（未认证主体更严格），接收方也可以在 QQ 里关闭“允许机器人主动发送”。提醒类应用每天只有几条消息，一般不会触及限制。

机器人还支持**查询指令**：把 `生日`、`纪念日` 或 `倒计时` 发给它（私聊或群里 @它），它会回复该类**全部**启用事件的清单（名称、日期、下次是哪天、还剩多少天）。适合在开放平台的“菜单配置”里建几个菜单，触发方式选“发送指令”、指令就填这几个词，点菜单即查。查询不影响每日定时提醒。

### 5. QQ 机器人（OneBot v11）
这是 NapCatQQ、Lagrange、LLOneBot 等第三方实现使用的协议，和上面的官方机器人不是一回事。正向 WebSocket 填机器人提供的 `ws_url`，反向 WebSocket 填本程序监听的端口；`user_ids`、`group_ids` 填接收私聊、群聊提醒的 QQ 号和群号。

### 6. 微信测试号（公众号模板消息，个人自用免费）
用[微信公众平台接口测试帐号](https://mp.weixin.qq.com/debug/cgi-bin/sandboxinfo)的模板消息推送，无需认证公众号，个人自用足够（参考项目 [go-wxpush](https://github.com/hezhizheng/go-wxpush)）：

1. 打开测试号管理页，复制顶部的 **`appID`** 和 **`appSecret`**（只用推送的话，“接口配置信息”“JS 接口安全域名”两栏**不用填**）。
2. 在「模板消息接口」新增一个测试模板：标题随意（如“提醒”），模板内容写两行 `{{title.DATA}}` 和 `{{content.DATA}}`，前面加一点固定文字更稳妥（纯占位符可能不显示），例如：
   ```
   纪念日提醒：{{title.DATA}}

   {{content.DATA}}
   ```
   保存后复制 **`模板ID`**。
3. 用「测试号二维码」扫码关注这个测试号（每台手机关注一次即可），管理页会显示你的 **`OpenID`**（长串）。
4. 把这三样填进 `config.yaml` 的 `wechat_test`（或在管理页“推送设置 → 微信测试号”里填），推送会以微信服务通知的形式出现在微信聊天列表里。

微信测试号只做**推送**；交互查询（发消息问清单）请用 QQ 官方机器人，它不需要公网地址。

### 7. 天气（和风天气，可选）
在[和风天气控制台](https://console.qweather.com)注册（免费），拿到**API Host**（控制台 → 设置 → 开发者信息，形如 `abc123.re.qweatherapi.com`）和 **API Key**，在管理页“推送设置 → 天气”里填上并启用。功能：

- **每日天气日报**：每天到点（`builtin_push_time`）发一条“当前天气 + 未来三天 + 带伞/添衣提示”，当天没有提醒也发，当日只发一次；
- **提醒附带天气**：有提醒的日子，天气附在提醒正文后面；
- **QQ 查询**：给机器人发 `天气` 随问随答。
- **多城市**：城市一行一个，支持精确到区/县（写全名更好认，如“深圳市南山区”）、LocationID 或 `经度,纬度`；单城市是紧凑格式，多城市每城一段。某个城市获取失败不影响其它城市，会在结果里标注原因。免费额度每天几百次调用，自用足够。

### 8. 内置提醒（节假日 / 节气 / 节日，可选）
管理页“推送设置 → 内置提醒”里按类开关，每类可单独设提前天数：

- **法定节假日**：元旦、春节、清明、劳动节、端午、中秋、国庆（按农历/节气换算，不做调休推演，以官方安排为准）；
- **二十四节气**：全部 24 个（清明归入法定节假日一类，避免重复）；
- **传统节日**：除夕、元宵、七夕、重阳、腊八、小年；
- **现代节日**：情人节、妇女节、青年节、儿童节、618、教师节、双十一、双十二、圣诞节、母亲节、父亲节、感恩节。

内置提醒在 `builtin_push_time`（与你自己事件的 `push_time` 分开配置、错开推送）随检查推送、走相同渠道与去重；它们**不出现在事件列表和 QQ 查询里**（那两处只看你自己建的事件）。

---

## 二、 在飞牛OS (fnOS) NAS 上部署

### 1. 准备目录与配置
1. 将整个 `anniversary-notifier` 文件夹上传到飞牛OS 的某个存储目录（例如 `/vol1/1000/docker/anniversary-notifier`）。
2. 复制 `config.example.yaml` 为 `config.yaml`，按注释填入你的 Token、邮箱和纪念日列表；也可以先保持默认，启动后在管理页的“推送设置”里填写。

### 2. 使用飞牛OS Docker Compose 部署（推荐）
在飞牛OS **Docker -> Compose -> 新增项目** 中选择该目录（或粘贴 `docker-compose.yml`），点击构建并启动：

```bash
docker compose up -d --build
```

查看运行日志：
```bash
docker compose logs -f
```

### 3. 测试推送与模拟日期（强烈建议先测试）
进入容器或通过 `docker compose exec` 测试：

```bash
# 1. 测试所有已启用的推送渠道是否能正常收到消息
docker compose exec anniversary-notifier python main.py --test-push

# 2. 模拟指定日期（例如模拟 2027-05-13，不会真实发送，只预览内容）
docker compose exec anniversary-notifier python main.py --dry-run --date 2027-05-13

# 3. 预览“生日当天 0 点连发”的消息（不会真实发送）
docker compose exec anniversary-notifier python main.py --midnight-burst --dry-run --date 生日当天日期
```

**生日 0 点连发**（`schedule.birthday_midnight_burst`，默认开）：生日当天 **00:00** 会连发 5 条倒计时提醒（“倒计时 5！…2！”→ 最后一条“🎂 生日快乐”），走与日常提醒相同的渠道；每天 `push_time` 的日常提醒照常另发一条，两者互不去重。可在管理页“推送设置 → 定时”里关掉。注意：连发只在 00:00 这个时间点触发，程序当时没在运行就会错过（不会补发）；QQ 官方机器人对主动消息有每日条数限制，5 条里可能有部分发送失败，Bark / 微信测试号不受影响。

### 4. 在 NAS 上使用管理页
管理页默认只监听容器内部的 `127.0.0.1`，从宿主机和局域网都打不开。需要在浏览器里使用时：

1. 把 `config.yaml` 的 `web.host` 改为 `0.0.0.0`。
2. 取消 `docker-compose.yml` 里 `8765:8765` 端口映射的注释，重新 `docker compose up -d`。
3. 用 `http://NAS的IP:8765` 打开。`docker-compose.yml` 挂载的是整个目录而不是单个配置文件，管理页才能保存。

---

## 三、 本地 / VPS 直接用 Python 运行（可选）

```bash
pip install -r requirements.txt
cp config.example.yaml config.yaml
# 常驻运行：按 config.yaml 的 push_time 每日触发，同时在本机提供管理页 http://127.0.0.1:8765
python main.py
# 测试所有已启用的推送渠道
python main.py --test-push
# 模拟某一天（不会真实发送，只预览内容）
python main.py --dry-run --date 2026-12-03
# 或者配合系统 crontab 每天 08:30 执行一次：
# 30 8 * * * cd /path/to/anniversary-notifier && python3 main.py --once >> /var/log/anniversary.log 2>&1
```

## 四、可视化管理页

启动 `python main.py` 后，在浏览器打开 `http://127.0.0.1:8765`。页面基于 Vue 3 + Element Plus，库文件放在 `app/web_static/vendor/`，不依赖外网 CDN，也不需要安装 Node.js 或执行构建。

**“事件”页签**：新增、编辑、删除纪念日、生日和一次性倒计时，表格里的开关可以直接停用或启用，“倒计时”一栏显示距离下一次还有多少天。

- 纪念日和生日可填写 `MM-DD`，程序会按每年重复计算。
- 一次性倒计时必须填写完整的 `YYYY-MM-DD`。
- 农历事件可以勾选“按农历闰月计算”。
- 提前提醒天数留空时使用“推送设置”里的默认值；`0` 表示当天提醒，多个天数用逗号分隔。

**“推送设置”页签**：填写 WxPusher、邮件、Bark、QQ 机器人（OneBot v11）、QQ 官方机器人、微信测试号的参数，以及每日检查时间和时区。密钥类字段默认隐藏，点输入框右侧的图标可以显示。QQ 官方机器人的接收人通过绑定码绑定，绑定成功会直接写入配置，不需要再点保存。

- “保存设置”：写回 `config.yaml`，下一次定时检查时生效；QQ 机器人反向 WebSocket 的改动会在约 30 秒内自动重新加载，QQ 官方机器人保存后立即连接或断开。
- “保存并发送测试消息”：保存后立即向所有已启用的渠道发送一条测试消息，并逐个渠道显示成功或失败原因。
- 已启用的渠道如果缺少必填项，或仍是 `config.example.yaml` 里的示例值，保存会被拒绝并给出提示。
- 保存时 `config.yaml` 会被整个重写，文件里手写的注释会丢失。

管理页没有登录功能，只应在本机或可信局域网内使用。要从局域网访问，请把 `config.yaml` 的 `web.host` 改成 `0.0.0.0`，在 Docker Compose 中映射 `8765:8765`，并用 IP 地址打开页面（出于安全考虑，页面只接受通过 IP 或 `localhost` 直接发起的请求）。

## 五、开发说明

- 运行测试：`python -m pytest`
- 前端页面是 `app/web_static/index.html` 和 `app/web_static/app.js`，修改后刷新浏览器即可，不需要重启进程。
- 升级前端库：用 `npm pack vue element-plus` 下载官方包，把 `dist/vue.global.prod.js`、`dist/index.full.min.js`、`dist/index.css`、`dist/locale/zh-cn.min.js` 复制到 `app/web_static/vendor/`（文件名保持不变），并同步修改 `index.html` 里引用的版本号。
