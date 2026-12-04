# daily-weather-push｜GitHub Actions 每日天气决策推送

[![CI](https://github.com/Umarles/daily-weather-push/actions/workflows/ci.yml/badge.svg)](https://github.com/Umarles/daily-weather-push/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

> Mobile-first daily weather push powered by GitHub Actions: rain/UV/clothing/running decisions every morning, plus midday alerts only when the afternoon forecast meaningfully changes.

零服务器的**每日天气推送 / 天气早报**工具：基于 **GitHub Actions + Open-Meteo / 和风天气**，通过 **WxPusher / 个人邮箱 SMTP / PushPlus** 把气象数据直接翻译成手机端一眼可读的行动结论（带不带伞/穿什么鞋、防晒时段能不能打伞、怎么穿衣、日落与跑步、晾晒与保湿），支持**12 点仅变盘补推**与**公开仓库自用隐私保护**。

## 手机端天气早报示例

```markdown
### 北京（2026-11-29 晴）

- ☔ **降雨**：无需带伞，风温和
- ☀️ **防晒**：**需防晒** 11–14点（峰值**3.6**@12点），**可打伞防晒**；另10–11点、14–15点防晒黑可打伞/涂防晒
- 💧 **保湿**：**重点保湿**（干冷，建议厚涂乳液或叠加面霜+护唇）
- 🧥 **穿衣**：0~7℃ / 体感**-4~3℃**（比昨冷3℃），羽绒服/厚棉服
- 🏃 **跑步**：16:50日落，**注意**（偏冷(-3℃)；体感-3~2℃）

| 时段 | 温/体感 | UV/雨 |
| :--- | :--- | :--- |
| 早08–11 | 0~3/-4~0℃ | 0.2~2.1 / 0% |
| 午12–16 | 4~7/1~3℃ | 0.3~3.6 / 0% |
| 晚17–23 | 0~5/-3~2℃ | 0 / 0% |

> 湿度36%(宜晾晒) | AQI 58良 | Open-Meteo
```

## 核心特性

- **极简手机排版**：3 列防折行分时段表 + 顶部 5–6 行决策结论，适配窄屏 App 与邮件。
- **贴合日常的行动判断**：
  - **降雨/降雪与穿鞋**：区分「可能有雨(备伞)」、零星/小/中/大雨与降雪，中大雨提醒慎穿网面鞋；撑伞风力只按降雨时段判定。
  - **两档校准 UV 与打伞防晒**：优先 Open-Meteo CAMS 气溶胶修正 UV + 阴天云量衰减；`UVI ≥ 3` 提示核心防晒并按风力判断能否打伞，`2.0 ≤ UVI < 3` 补充防晒黑/UVA 提醒。
  - **4 档护肤保湿强度**：结合**露点温度（真实空气含水量）+ 相对湿度 + 低温大风**，每天稳定输出**清爽 / 常规 / 加强 / 重点保湿** 4 档建议（避免湿冷天误判）。
  - **穿衣、湿度与晾晒**：兼顾早晚低温与午后升温大温差叠穿、对比昨天体感涨跌、自动识别湿冷/闷热并给出室外晾晒提示。
  - **日落与傍晚跑步**：自动附带日落时刻与 17–22 点跑步适宜度；明日仅在明显降温/降雨/大风时出现预热行。
- **准点防漏推 + 12 点静默变盘复核**：早报采用错峰双窗口（`07:11` 主发 + `07:39` 兜底）并内置**当日早报快照幂等去重**（`--skip-if-sent`）；若需彻底摆脱 GitHub Actions 原生 `schedule` 队列延迟，可免费配合 `cron-job.org` 定时调用 `workflow_dispatch`（原生 `cron` 自动降级为不重发兜底）。午间 `11:37` 对比早报快照，**仅下午显著变盘才补推**，平时零打扰。
- **公开仓库自用隐私加固**：
  - 私人地点全放 GitHub Secrets；GitHub Actions 下默认强制脱敏日志与异常栈，不输出地名、坐标或正文；
  - 支持可选 `SNAPSHOT_KEY` 对 Actions Cache 做 **AES-256-GCM 认证加密**，防止公开仓库 Fork PR 读取明文快照。
- **多地点 / 双源兜底 / 失败自检**：`ACTIVE_LOCATION` 支持单点或逗号分隔多点；默认零配置 Open-Meteo，可选叠加和风天气（EdDSA JWT / API Key）官方预警；任务失败发脱敏告警，附月度自动保活。

## 用 GitHub Actions 部署天气推送（3 分钟上线）

1. **Fork 本仓库**，进入你的仓库 **Actions** 页面启用 Workflows。
2. 打开 **Settings → Secrets and variables → Actions → Secrets** 配置：
   - **推送通道（三选一，按 WxPusher → 邮箱 → PushPlus 自动识别）**：
     - **WxPusher（免费，需装 WxPusher App，支持安卓/iOS/鸿蒙）**：填 `WXPUSHER_APP_TOKEN`（`AT_` 开头）与 `WXPUSHER_UID`（`UID_` 开头）。
     - **个人邮箱 SMTP（永久免费，QQ 邮箱可配合微信「QQ邮箱提醒」）**：填 `SMTP_USER`（如 `123456@qq.com`）与 `SMTP_PASS`（SMTP 授权码）；可选 `SMTP_HOST` / `SMTP_PORT` / `SMTP_TO`。
     - **PushPlus（兼容已实名账号）**：填 `PUSHPLUS_TOKEN`。
   - **自定义地点（公开仓库强烈建议放 Secrets）**：
     - 单地点快捷写法：`LOCATION_NAME`、`LOCATION_LAT`、`LOCATION_LON`；
     - 或多地点管理：填 `LOCATIONS_JSON`（如 `{"campus":{"name":"校区","lat":30.0,"lon":114.0},"home":{"name":"家乡","lat":28.0,"lon":113.0}}`）+ `ACTIVE_LOCATION`（填 `campus` 单发，或 `campus,home` 同时发两地）。
   - **可选隐私加固**：`SNAPSHOT_KEY`（任意随机长字符串，配置后自动用 AES-256-GCM 加密早报快照缓存）。
   - **可选和风天气官方预警**：JWT 填 `QWEATHER_API_HOST` / `QWEATHER_DEVELOPER_ID` / `QWEATHER_PROJECT_ID` / `QWEATHER_KEY_ID` / `QWEATHER_PRIVATE_KEY`，或 API Key 填 `QWEATHER_API_HOST` / `QWEATHER_API_KEY`。
3. 进入 **Actions → Daily Weather Push → Run workflow**（`mode=morning`）试跑验收。
4. **（可选，强烈推荐）彻底解决 GitHub Actions 定时延迟**：GitHub 原生 `schedule` 高峰期可能延迟数小时。可在免费服务 [cron-job.org](https://cron-job.org/) 创建每天 `07:30` / `11:45` 的 POST 请求触发 `workflow_dispatch`（请求地址 `https://api.github.com/repos/<用户名>/<仓库名>/actions/workflows/weather.yml/dispatches`，Header 带仅含单仓库 `Actions: Read and write` 权限的 Fine-grained PAT，早报 Body 填 `{"ref":"main","inputs":{"mode":"morning","skip_if_sent":"true"}}`，午间 Body 填 `{"ref":"main","inputs":{"mode":"noon"}}`）。原生 `cron` 会自动检测当日快照并跳过，既准点又不重发。

> 隐私说明：查询天气时会把经纬度发往 Open-Meteo / 和风天气，推送时会把地点名称发往你选择的通知通道；请勿将任何工作流改成在 `pull_request_target` 中执行 PR 代码。

## 本地开发与测试

```bash
# 本地预览（不发通知、不写缓存）
python weather_brief.py --mode morning --dry-run
python weather_brief.py --mode noon --dry-run

# 运行单元测试与 Ruff 静态检查
python -m unittest discover -s tests -v
ruff check src tests weather_brief.py
```

## License

[MIT](LICENSE)
