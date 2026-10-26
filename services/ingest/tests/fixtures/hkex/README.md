# 港交所（HKEXnews 披露易）接口样本

全部文件是 **2026-10-26 从 `www1.hkexnews.hk` 公开接口录制的真实响应**（T30 录制）。只带浏览器
`User-Agent` 即可，无需 Referer 和 Cookie。

| 文件 | 请求 |
|---|---|
| `real_appactive_sehk_c.json` | `GET https://www1.hkexnews.hk/ncms/json/eds/appactive_app_sehk_c.json`（"申請版本及聆訊後資料集"列表，当日 343 个申请人；简中/英文版分别是 `..._app_sehk_sc.json` / `..._app_sehk_e.json`） |
| `real_prefix_02513.json` | `GET https://www1.hkexnews.hk/search/prefix.do?&callback=callback&lang=EN&type=A&name=02513&market=SEHK`（代码 → 内部 stockId；JSONP `callback({...});`，录制文件已剥外衣） |

## 结构（实测）

`appactive_app_sehk_c.json`：

```
{ "genDate": "<毫秒时间戳字符串>", "uDate": "26/10/2026", "app": [ ... ] }
```

每个申请人：

| 字段 | 含义 |
|---|---|
| `id` | 申请人内部编号（详情页与文件目录用） |
| `a` | 申请人名称 |
| `s` | `A` = 主板（SEHK），`G` = GEM |
| `d` | 申请日期 `DD/MM/YYYY` |
| `ls` | **文件列表**：`[{d, nF?, nS1?, nS2?, u1, u2?}]` |
| `hasPhip` | 是否已有聆讯后资料集（PHIP） |
| `w` | 警告/提示文件路径 |

`ls[]` 里：`d` 发布日期，`nF` 文件类别（如 `申請版本（第一次呈交）`、`聆訊後資料集（第一次呈交）`、
`整體協調人公告－委任`），`nS1`/`nS2` 子类别（`全文檔案`、`多檔案`），`u1` 全文 PDF，
`u2` 多檔案索引 HTML。**下载地址 = `https://www1.hkexnews.hk/app/` + `u1`**（例：
`https://www1.hkexnews.hk/app/sehk/2025/107796/documents/sehk25101701816_c.pdf`，实测 200，1.86 MB）。

`real_appactive_sehk_c.json` 里 `id = 107796`（思卓基礎設施私募資本開放式基金公司）是最小样例：
2 条文件、`hasPhip=false`、`ls[1].nS1 == 多檔案`。

## 没有录到的部分

- **单个申请人的独立 JSON**不存在：`/ncms/json/eds/app_<id>_*.json` 等猜测路径全部 404；
  文件列表只由 `appactive_*` 的 `ls` 数组提供。申请人目录 `https://www1.hkexnews.hk/app/<s>/<year>/<id>/`
  也是 404，不要构造目录列表请求。
- **HKEXnews titleSearchServlet（公告、配发结果）**：录到了 200 但 `result:"[]"`（`stockId` 与日期范围组合
  未命中），无法作为正例。港股 `allotment_result` 的采集放在 M3 的 `hkex` 采集器里用
  `documentType` + `t1code` 过滤重试；**测试只断言请求参数和空结果的处理**，不伪造公告样本。
