# weather-brief

[![CI](https://github.com/Umarles/weather-brief/actions/workflows/ci.yml/badge.svg)](https://github.com/Umarles/weather-brief/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

基于 **GitHub Actions** 的手机优先极简天气决策简报（支持 **WxPusher / 邮箱 SMTP / PushPlus**）：零服务器成本，一眼看完「带不带伞/穿什么鞋、涂不涂防晒、怎么穿衣、日落与跑步、晾晒与保湿」，并支持**午间静默复核**、**多地点推送**、**失败自检告警**与**公开仓库日志脱敏**。

## 手机端卡片效果示例

```markdown
### 北京（2026-11-29 晴）

- ☔ **降雨**：无需带伞，风温和
- ☀️ **防晒**：**需防晒** 11–14点（峰值**3.6**@12点），**可打伞防晒**
- 🧥 **穿衣**：0~7℃ / 体感**-4~3℃**（比昨冷3℃），羽绒服/厚棉服
- 🏃 **跑步**：16:50日落，**注意**（偏冷(-3℃)；体感-3~2℃）

| 时段 | 温/体感 | UV/雨 |
| :--- | :--- | :--- |
| 早08–11 | 0~3/-4~0℃ | 0.2~2.1 / 0% |
| 午12–16 | 4~7/1~3℃ | 0.3~3.6 / 0% |
| 晚17–23 | 0~5/-3~2℃ | 0 / 0% |

> 湿度36%(宜晾晒/偏干注意保湿) | AQI 58良 | Open-Meteo
```

## 核心特性

- **极简手机排版**：3 列防折行分时段表 + 顶部 4–5 行决策结论，适配窄屏 App 与微信预览。
- **实用生活细节**：
  - **雨强与穿鞋**：区分零星小雨 / 小雨 / 中雨 / 大雨，中大雨自动提醒慎穿网面鞋；结合阵风 km/h 与风力等级提醒是否易翻伞。
  - **校准 UV 防晒**：优先使用含气溶胶/臭氧修正的 CAMS UV + 阴天云量衰减，标出 UVI ≥ 3 时段与高低区间。
  - **湿度、晾晒与保湿**：自动识别湿冷 / 闷热体感，并在底部给出「宜晾晒 / 不宜室外晾晒」「偏干注意保湿」短提示。
  - **对比昨天与明日预热**：体感较昨天变化 ≥ 2℃ 时自动提示；明天仅在大幅降温 ≥ 5℃ / 明显降雨 / 5 级大风时出现预热行。
  - **傍晚跑步 + 日落**：自动附带当日日落时刻与 17–22 点适宜度。
- **12 点静默变盘复核**：早报北京时间 `07:45` 触发，午间 `11:45` 对比早报缓存快照，**仅下午显著变盘才补推**，平时零打扰。
- **多地点 & 双数据源 & 失败自检**：
  - `ACTIVE_LOCATION` 支持单地点（如 `campus`）或逗号分隔多地点（如 `campus,home`），各点快照相互隔离。
  - 默认零配置走 [Open-Meteo](https://open-meteo.com/)；可选接入和风天气（支持 EdDSA JWT 与 API Key）叠加官方预警，异常时自动退回 Open-Meteo。
  - 任务异常时触发脱敏失败提醒，并附带月度自动保活（[keepalive.yml](.github/workflows/keepalive.yml)）。
- **公开仓库隐私保护**：个人坐标放 GitHub Secrets，CI 默认开启 `--mask-logs`，公开日志与缓存 Key 不暴露地名、坐标或正文。

## 项目结构

```text
├── weather_brief.py                 # CLI 兼容入口
├── config.json                      # 通用示例地点、模块开关与判断阈值
├── pyproject.toml                   # Ruff 静态检查与项目元数据
├── src/weather_brief/
│   ├── models.py                    # 数据模型
│   ├── config.py                    # 多地点解析与功能开关
│   ├── utils.py                     # 指数退避重试、日志脱敏、风力/AQI 计算
│   ├── providers/                   # Open-Meteo 与和风天气双源融合
│   ├── analyzer.py                  # 雨强/湿度/UV/跑步/昨今明与午间变盘决策引擎
│   ├── renderer.py                  # 极简手机 Markdown 与邮件 HTML 排版
│   ├── notifiers.py                 # WxPusher / SMTP Email / PushPlus 与失败告警
│   └── cli.py                       # 单/多地点调度入口
├── tests/test_weather_brief.py      # 单元测试
└── .github/workflows/               # weather.yml / ci.yml / keepalive.yml
```

## 快速部署（Fork 后 3 分钟上线）

1. **Fork 本仓库**，进入仓库 **Actions** 页面启用 Workflows。
2. 打开 **Settings → Secrets and variables → Actions → Secrets** 配置：
   - **推送通道（三选一，推荐前两种完全免费，按 WxPusher → 邮箱 → PushPlus 自动识别）**：
     - **WxPusher（免费，需装 WxPusher App，支持安卓/iOS/鸿蒙）**：填 `WXPUSHER_APP_TOKEN`（`AT_` 开头）与 `WXPUSHER_UID`（`UID_` 开头）。
     - **个人邮箱 SMTP（永久免费，QQ 邮箱可配合微信「QQ邮箱提醒」）**：填 `SMTP_USER`（如 `123456@qq.com`）与 `SMTP_PASS`（SMTP 授权码）；可选 `SMTP_HOST` / `SMTP_PORT` / `SMTP_TO`。
     - **PushPlus（兼容已实名账号）**：填 `PUSHPLUS_TOKEN`。
   - **私人地点（公开仓库强烈建议放 Secrets）**：
     - 单地点快捷写法：`LOCATION_NAME`、`LOCATION_LAT`、`LOCATION_LON`；
     - 或多地点管理：填 `LOCATIONS_JSON`（如 `{"campus":{"name":"校区","lat":30.0,"lon":114.0},"home":{"name":"家乡","lat":28.0,"lon":113.0}}`）+ `ACTIVE_LOCATION`（填 `campus` 单发，或 `campus,home` 同时发两地）。
   - **可选：接入和风天气官方预警**：
     - **JWT（推荐）**：填 `QWEATHER_API_HOST`、`QWEATHER_PROJECT_ID`、`QWEATHER_KEY_ID`、`QWEATHER_PRIVATE_KEY`（Ed25519 私钥 PEM，`.gitignore` 已屏蔽 `*.pem`）；
     - **或 API Key**：填 `QWEATHER_API_HOST`、`QWEATHER_API_KEY`。
3. 进入 **Actions → Daily Weather Brief → Run workflow**（`mode=morning`）试跑验收。

## 本地开发与测试

```bash
# 本地预览（不发通知）
python weather_brief.py --mode morning --dry-run
python weather_brief.py --mode noon --dry-run

# 运行单元测试与 Ruff 检查
python -m unittest discover -s tests -v
ruff check src tests weather_brief.py
```

## License

[MIT](LICENSE)
