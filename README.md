# weather-brief

基于 **GitHub Actions** 的每日天气决策简报（支持 **WxPusher 微信 / 邮箱 SMTP / PushPlus** 多通道推送）：零服务器成本，把枯燥的气象指标直接翻译成「带不带伞、涂不涂防晒、怎么穿衣、傍晚适不适合跑步」的一眼结论，并支持**午间静默复核**（只在下午天气显著变盘时补推）与**公开仓库隐私保护**。

## 特性

- **一眼决策看板**：早报北京时间 **07:45** 触发（08:00 前送达微信），包含：
  - 官方气象预警置顶（配置和风天气时自动启用）
  - 伞与风：按降水概率/雨量提醒带伞，结合**阵风 km/h 与风力等级**提示是否易翻伞
  - 防晒：按逐小时 **UVI ≥ 3** 给出需要防晒的具体时段与峰值
  - 穿衣：按**体感温度与昼夜温差**给叠穿建议
  - 傍晚运动（17:00–22:00）：结合降雨、阵风、体感与 AQI 给跑步适宜度
  - 早 / 午 / 晚分时段精简明细表
- **12 点智能变盘复核**：北京时间 **11:45** 自动比对早报快照，仅在下午出现以下任一变化时补推，平时不打扰：
  - 降雨风险突增（概率跨过 40% 且较早报上升 ≥ 20%，或新增 ≥ 0.5 mm 降水）
  - 最大阵风跨过 29 km/h（5 级）或较早报暴增 ≥ 10 km/h
  - 下午 UVI 由 `< 3` 升至 `≥ 3`
  - 下午/晚间最低体感温度较早报骤降 ≥ 4℃
  - 新增气象局官方预警
- **双源融合与自动兜底**：
  - **零配置开箱即用**：默认通过 [Open-Meteo](https://open-meteo.com/) 拉取逐小时天气与空气质量，无需注册任何气象 API。
  - **进阶推荐（和风天气 QWeather）**：支持和风官方推荐的 **EdDSA (Ed25519) JWT 认证**（兼容 API Key），自动接入国内 1 km 级预报与官方预警，并由 Open-Meteo 补齐逐小时阵风/UV/体感；和风接口异常时无缝回退 Open-Meteo。
- **公开仓库自用隐私安全**：
  - 个人地点与坐标完全通过 GitHub Secrets 传入，仓库代码不含隐私位置；
  - GitHub Actions 工作流默认开启 `--mask-logs`，公开运行日志和缓存 Key 均不打印地名、坐标、标题或推送正文。
- **自动保活**：附带每月 1 号执行的 [keepalive.yml](.github/workflows/keepalive.yml)，避免仓库连续 60 天无提交被 GitHub 暂停定时任务。

## 微信推送效果示例

```markdown
### 北京 今日天气决策（2026-11-29）

#### 今日一眼结论
- ☔ **伞与风**：**无需带伞**（全天降水概率最高 0%）；风力温和（持续风≤12，最大阵风 22 km/h/4级）
- ☀️ **防晒**：**需要防晒**：11:00–14:00 UVI ≥ 3（峰值 **3.6** @ 12:00）
- 🧥 **穿衣**：气温 2–13℃ / 体感 **0–11℃**；厚外套/轻羽绒 + 卫衣或毛衣（体感温差 11℃，建议方便穿脱的叠穿）
- 🏃 **傍晚跑步（17–22点）**：**凑合/注意**（偏冷(体感1℃)；体感 1–8℃）

#### 分时段明细
| 时段 | 天气 / 温度(体感) | 阵风 | UV | 降水 |
| :--- | :--- | :--- | :--- | :--- |
| 早 08–11 | 晴 3–10℃(0–8℃) | 20km/h(4级) | 3.1 | 0% |
| 午 12–16 | 晴 11–13℃(9–11℃) | 22km/h(4级) | 3.6 | 0% |
| 晚 17–23 | 晴 2–9℃(0–7℃) | 16km/h(3级) | 0.2 | 0% |
```

## 快速部署（Fork 后 3 分钟上线）

### 1. Fork 本仓库并启用 Actions
Fork 仓库后，进入你的仓库 **Actions** 页面启用 Workflows。

### 2. 配置 GitHub Secrets
打开仓库 **Settings → Secrets and variables → Actions → Secrets**：

#### 必填：任选一种推送通道（三选一，推荐前两种完全免费）

程序自动按 **WxPusher → 邮箱 SMTP → PushPlus** 顺序识别已配置通道（也可通过 `NOTIFY_CHANNEL` 手动指定）：

1. **WxPusher 推送（免费，免付费实名，需安装 WxPusher App，支持安卓 / iOS / 鸿蒙）**：
   - 登录 [WxPusher 后台](https://wxpusher.zjiecode.com/admin/) 微信扫码创建应用获取 `appToken`（`AT_` 开头），安装 WxPusher App 登录订阅该应用并复制你的 `UID`（`UID_` 开头）。
   - 添加 2 个 Secrets：`WXPUSHER_APP_TOKEN`、`WXPUSHER_UID`。
2. **个人邮箱 SMTP（永久免费、不依赖第三方平台；QQ 邮箱配合微信「QQ邮箱提醒」一样弹窗）**：
   - 添加 2 个 Secrets：`SMTP_USER`（完整邮箱地址，如 `123456@qq.com`，自动推断 `smtp.qq.com` / `smtp.163.com`）、`SMTP_PASS`（邮箱 SMTP 授权码）。
   - 可选：`SMTP_HOST`（非主流邮箱时填写）、`SMTP_PORT`（默认 `465` SSL）、`SMTP_TO`（默认发给自己）。
3. **PushPlus（兼容已实名老用户）**：
   - 添加 1 个 Secret：`PUSHPLUS_TOKEN`。

#### 自定义你的地点（公开仓库强烈建议放 Secrets，不改 `config.json`）
支持两种方式（二选一）：

- **单地点（最简）**：设置 `LOCATION_NAME`（如 `我的校区`）、`LOCATION_LAT`（纬度）、`LOCATION_LON`（经度）。
- **多地点一键切换**：设置 `LOCATIONS_JSON` 和 `ACTIVE_LOCATION`：
  ```json
  {
    "campus": {"name": "校区名称", "lat": 30.0000, "lon": 114.0000},
    "home": {"name": "家乡名称", "lat": 28.0000, "lon": 113.0000}
  }
  ```
  再把 `ACTIVE_LOCATION` 设为 `campus` 或 `home`，寒暑假只需改这一个 Secret 即可切换。

#### 可选进阶：接入和风天气 JWT（Ed25519，2027 年长期可用）
1. 本地用 OpenSSL 生成一对 Ed25519 密钥（**切勿提交私钥，`.gitignore` 已屏蔽 `*.pem`**）：
   ```bash
   openssl genpkey -algorithm ED25519 -out ed25519-private.pem
   openssl pkey -in ed25519-private.pem -pubout -out ed25519-public.pem
   ```
2. 登录 [和风天气控制台](https://console.qweather.com/) 完成实名认证 → 创建项目 → 添加 **JWT** 凭据并粘贴 `ed25519-public.pem` 的内容。
3. 在 GitHub Secrets 添加以下 4 项：
   | Secret 名 | 来源 |
   | :--- | :--- |
   | `QWEATHER_API_HOST` | 控制台 **设置** 页的专属 API Host（如 `xxxxxx.qweatherapi.com`） |
   | `QWEATHER_PROJECT_ID` | 项目管理页的 **项目 ID**（JWT `sub`） |
   | `QWEATHER_KEY_ID` | JWT 凭据的 **凭据 ID**（JWT `kid`） |
   | `QWEATHER_PRIVATE_KEY` | `ed25519-private.pem` 完整内容（含 `BEGIN/END PRIVATE KEY`） |

> 兼容提示：如果你暂时只有和风 API Key，也可只填 `QWEATHER_API_HOST` 与 `QWEATHER_API_KEY`；若同时配置 JWT，程序会自动优先使用 JWT。

### 3. 手动试跑一次
进入仓库 **Actions → Daily Weather Brief → Run workflow**，选择 `mode=morning` 运行，几十秒后微信即可收到简报。

## 自定义阈值与本地测试

各项判断阈值（降水概率、阵风等级、防晒 UV 线、跑步时段、午间变盘灵敏度）均集中在 [config.json](config.json) 中，可按需修改。

```bash
# 本地预览早报与午间复核（不推送微信）
python weather_brief.py --mode morning --dry-run
python weather_brief.py --mode noon --dry-run

# 运行单元测试（JWT 签名测试需安装 cryptography）
python -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
