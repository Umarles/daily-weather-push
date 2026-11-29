# Changelog

## 2.0.0 - 2026-11-29
- 重构为 `src/weather_brief/` 模块化包（`providers/`、`analyzer`、`renderer`、`notifiers`、`config`、`cli`），保留根目录 `weather_brief.py` 入口并接入 Ruff 静态检查。
- 手机端卡片瘦身重排：压缩为防折行 3 列紧凑表、精简短行结论、去掉具体风速数字改为防晒时段直接判断是否建议打伞。
- 新增湿度体验（湿冷/闷热）、晾晒与保湿提示、雨强分级（零星/小/中/大雨）与中大雨慎穿网面鞋提醒。
- 新增日落时间融入傍晚跑步建议、多地点逗号分隔推送支持、定时任务失败脱敏自检告警。

## 1.2.0 - 2026-11-29
- 新增指数退避请求重试、对比昨天体感涨跌、明日剧烈变天预热、功能模块开关与 `ci.yml` 自动单测。
- 校准 UV 指数（优先 Open-Meteo CAMS 含气溶胶口径 + 阴天云量保守衰减）并升级 GitHub Actions 至 Node 24 版本。

## 1.1.0 - 2026-11-29
- 升级为公开开源隐私版：支持和风天气 EdDSA JWT、WxPusher / SMTP Email / PushPlus 多通道推送、Secrets 地点覆盖与 `--mask-logs` 公开日志脱敏。
