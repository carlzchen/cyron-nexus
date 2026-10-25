# 进度（每波结束更新；新会话或上下文被压缩后从这里恢复）

| 波次 | 状态 | 合并 | 备注 |
|---|---|---|---|
| 1 | ✅ 已合并 | T01–T05、T07–T12（11/11） | 修复：opencode v2、T11 空 PR、main 隔离（见 decisions X01–X07） |
| 2 | 🔄 进行中 | — | 并行 3（X08） |
| 3 | 待派发 | — | 并行 4；T20 用 deepseek-v4-pro |
| 4 | 待派发 | — | T28 用 deepseek-v4-pro |

**下一步**：第 2 波结束 → DeepSeek 初审 + Claude 复核 → 合并 → main 上 make ci → `pipe.py cost` 记费用 → 写复盘 → 派第 3 波。
