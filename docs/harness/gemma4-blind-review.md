# 三模型中文质感盲评

2026 年 11 月 29 日采集两道原题下的六份答卷。每道题独立开启会话，题面是唯一的用户消息。编号随机分配一次，两道题沿用同一映射。采集回执、正文哈希和编号映射保存在本机 `.tmp/gemma4-blind/private/`。原文和初始人工评分表见 [eval_blind_outputs.md](evidence/gemma4-blind-20261129/eval_blind_outputs.md)。

| 模型 | 调用入口 | 本轮配置 |
| --- | --- | --- |
| Kimi K3 | Moonshot Chat Completions `kimi-k3` | 新请求仅含一条 `user` 消息。接口固定温度 `1.0`，推理和输出上限取默认值，回执模型 ID 为 `kimi-k3`。 |
| Gemini 4 Neon | Antigravity CLI `gemini-4-neon-high` | 锁定 High 思考档位，采样沿用入口默认设置。 |
| Claude Opus 5.5 | Antigravity CLI `claude-opus-5-5-medium` | 锁定 Medium 思考档位，采样沿用入口默认设置。 |

本轮按确认后的各入口默认采样运行。Antigravity 保留自身的会话设定，采集时没有添加系统提示，也未执行工具调用。按实际入口的默认中文风格解读结果。[Kimi 模型参数](https://platform.kimi.com/docs/api/models-overview)、[Antigravity 无交互模式](https://antigravity.google/docs/cli/headless/)、[Claude Opus 5.5 采样参数](https://platform.claude.com/docs/en/models/opus-5-5/migration-guide)

## 评分和汇总

每位评审填写两题各三份答卷，每份按 `4 / 3 / 3` 上限填写三个整数分项。提交成功后显示保存回执。网络中断时可重试同一票，汇总按独立票号计数。

评分页监听本机回环地址 `127.0.0.1:18736`，由 `gemma4_blind_review` 专用 NATFRP TCP 隧道提供 HTTPS 访问。公开路由提供评分页、前端资源和提交入口。部署记录和 `scores.sqlite` 保存在仓库忽略的 `.tmp/gemma4-blind/` 中。恢复服务时沿用本轮答卷包、数据库和隧道。[SakuraFrp 子域与 HTTPS](https://doc.natfrp.com/bestpractice/domain-bind.html)

```powershell
python -X utf8 -m playground.blind_review serve --packet .tmp/gemma4-blind/packet.json --db .tmp/gemma4-blind/scores.sqlite --port 18736
```

在仓库根目录导出截至当前的票数、各分项平均分和十分制总分平均分。报告包含未改写的答卷原文，零票时以 `—` 显示均值。

```powershell
python -X utf8 -m playground.blind_review report --packet .tmp/gemma4-blind/packet.json --db .tmp/gemma4-blind/scores.sqlite --out .tmp/gemma4-blind/eval_blind_outputs.md
```

## 验证

```powershell
python -X utf8 -m unittest discover -s java/src/test/python -p gemma4_blind_review_test.py -v
```
