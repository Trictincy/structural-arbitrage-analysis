# structural-arbitrage-analysis

对单个标的做**市场情绪与结构性约束**的量化分析框架。

不看基本面估值、护城河、长期成长空间，只看四件事：筹码在谁手里、情绪到没到极端、叙事和价格背离了多少、以及谁会被迫买卖。

## 四维打分

| 维度 | 权重 | 看什么 |
|---|---|---|
| A 叙事-价格背离 | 35% | 利好注入后价格的反应方向与幅度 |
| B 波动率微结构 | 25% | IV 分位、IV÷HV、25Δ skew、期限结构 |
| C 筹码拥挤度 | 25% | 持仓分布、卖方一致度、空头占比、量能 |
| D 板块广度 | 15% | 同板块标的与 ETF 的相对强弱 |

每维取值 −2 ~ +2，加权后落到五个区间：

| 区间 | 含义 |
|---|---|
| `[-2, -1.2]` | 极端出清区 —— 高赔率逆向买点窗口 |
| `(-1.2, -0.4]` | 偏冷观察区 —— 情绪偏弱，尚未极端错杀 |
| `(-0.4, 0.4)` | 中性噪音区 —— 机动仓按兵不动 |
| `[0.4, 1.2)` | 偏热警戒区 —— 叙事升温，注意拥挤 |
| `[1.2, 2]` | 极端拥挤区 —— 高赔率减仓／对冲窗口 |

## 目录结构

```
SKILL.md                       主流程（Step 0 ~ Step 4）
scripts/sentiment_math.py      技术面指标 + 加权打分（stdlib only）
scripts/option_iv.py           期权链抓取 + BS 反解 IV + skew/wall/max pain
references/scoring-rubric.md   打分锚点表 + 极端出清四要件 + 历史校准样本
references/data-sources.md     各数据源实测状态与降级方案
references/output-template.md  精简输出骨架与 SVG 占位符
assets/scorecard-template.svg  四维轨道评分卡模板
```

## 依赖

Python 3，**仅标准库**，无需 pip 安装。

行情数据优先走 IBKR Gateway（只读，端口 4001 实盘 / 4002 模拟）。期权链默认走 Nasdaq 公开接口，IV 由 Black-Scholes 二分法反解。

## 用法

**作为 WorkBuddy / Claude Code 技能**：把整个目录放到 `~/.workbuddy/skills/` 下即可被自动加载。

**单独跑脚本**：

```bash
# 技术面指标
python3 scripts/sentiment_math.py technicals --file bars.csv

# 四维加权打分
python3 scripts/sentiment_math.py score --a -1.5 --b -1.0 --c -1.0 --d -1.5

# 期权 IV / skew / 持仓墙
python3 scripts/option_iv.py UMAC --hv20 148.1 --hv60 112.6
```

## 数据源现状

期权数据这条路上踩过的坑都记在 `references/data-sources.md` 里。最要紧的一条：

> Alpha Vantage 免费档的 `REALTIME_OPTIONS` 返回的是**人工编造的示意样本**（标的代码 `XXYYZZ`、到期日 `2099-99-99`），不是真实数据。不要用。

## 免责

这是一个分析框架，不是投资建议。所有打分都是主观赋值，框架只保证赋值过程可追溯、口径一致，不保证结论正确。
