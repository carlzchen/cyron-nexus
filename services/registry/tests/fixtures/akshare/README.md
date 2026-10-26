# AKShare 对应公开源样本（A 股十大股东）

## 依赖现状（重要）

`akshare` **不在 `uv.lock` 里**，M2 任务也不能改依赖清单。因此 registry 的 AKShare 层**不 import akshare**，
而是直接调用 AKShare 同款公开接口（东方财富数据中心 `datacenter-web.eastmoney.com`）——这层只是取数，
不需要 akshare 的 DataFrame 加工。若后续规划者加入 akshare 依赖，替换 `providers/akshare.py` 内部实现即可，
契约和 fixture 不变。

## 录制

**2026-10-26 录制的真实响应**（T30）：

```
GET https://datacenter-web.eastmoney.com/api/data/v1/get
    ?sortColumns=HOLD_NUM&sortTypes=-1&pageSize=10&pageNumber=1
    &reportName=RPT_F10_EH_FREEHOLDERS&columns=ALL
    &filter=(SECUCODE%3D%22600519.SH%22)(END_DATE%3D%272025-06-30%27)
Referer: https://data.eastmoney.com/
User-Agent: <浏览器 UA>
```

文件：`real_top10_holders_600519_2025H1.json`（贵州茅台 600519，2025 年中报十大流通股东，10 条）。

对应 AKShare 的函数是 `stock_gdfx_top_10_em(symbol="sh600519", date="20250630")`。

## 结构

```
{"version": "...", "result": {"pages": 1, "data": [ {...}, ... ], "count": N}, "success": true, "message": "ok", "code": 0}
```

每条股东：`SECUCODE`（`600519.SH`）、`SECURITY_CODE`、`SECURITY_NAME_ABBR`、`HOLDER_NAME`（股东全称）、
`HOLDER_RANK`、`HOLD_NUM`（持股数，整数）、`FREE_HOLDNUM_RATIO`（**百分比数值**，如 `54.068...` 表示
54.07%，换算 0–1 的比例要除以 100）、`HOLD_NUM_CHANGE`（"不变"/数值）、`END_DATE`、`IS_HOLDORG`
（1 = 机构/公司，0 = 自然人）、`HOLDER_CODE`。

## 采集器语义（写进 M2 的 AKShare 层）

- 只对**已上市 A 股**使用（`entities.uscc` 或 `aliases` 能对上沪深股票代码）；港股、非上市、KYB 实体跳过
  （`skipped(not_applicable)`）。
- `result.pages > 1` 时分页取全；`success != true` 或 `code != 0` → `skipped(error)` + `provider_calls`
  记 `outcome='error'`，**不得**让 enumerate 任务失败（US-05 AC3 的降级要求）。
- 比例除以 100 后写成 `registry_facts.payload.holders[].ratio.value`（十进制字符串）。
- 不需要 key；但有免费频率限制，走 `rate_limit("akshare:<org>", ...)`，不加 daily quota。
