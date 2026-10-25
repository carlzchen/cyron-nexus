# 交易所接口样本

全部 JSON 都是 **合成样本**：字段名按 `kuaichengzhang/ipo-monitor` 实测过的接口结构手写，
值（公司名、编号、日期、文件路径）均为虚构，不是真实接口录制，也不包含任何真实个人或机构资料。
`_note` 字段说明每个样本的用途，适配器忽略该字段。

| 文件 | 用途 |
|---|---|
| `sse/search_page1.json` | SH_XM_LB 项目列表，board=科创板/主板 映射 |
| `sse/search_page_empty.json` | 分页越界：total=2、data=[] |
| `sse/search_missing_name.json` | 负例：缺 `companyFullName` |
| `sse/files.json` | GP_COMMON_FILE_SEARCH：I0011 两个版本、I0012、I0020、I0021 三轮回复 |
| `sse/files_missing_path.json` | 负例：缺 `filePath` |
| `szse/search_page1.json` | projectrends/query，board=创业板/主板 映射 |
| `szse/details.json` | projectrends/details：`enquiryResponseAttachment` 乱序，考轮次排序 |
| `szse/details_missing_audit_status.json` | 负例：缺 `auditst` |

## 真实录制样本（2026-10-26，最终审查时从交易所公开接口录制）

最终审查第一次 `make up` 时发现：上面的合成样本字段名与真实接口不一致（SSE 没有 `companyFullName`/`board`，SZSE 没有 `auditst`/`jbzl`，搜索参数名也不对），所以适配器在 CI 里全绿、连真实接口就 502。以下文件是真实响应原样保存，**以它们为准**：

| 文件 | 请求 |
|---|---|
| `sse/real_search_moore.json` | `commonSoaQuery.do?sqlId=SH_XM_LB&stockAuditName=摩尔线程`（Referer: https://kcb.sse.com.cn/） |
| `sse/real_by_ref_2098.json` | `sqlId=SH_XM_LB&stockAuditNum=2098` |
| `sse/real_files_2098.json` | `sqlId=GP_COMMON_FILE_SEARCH&auditId=2098`；下载地址 = `https://static.sse.com.cn/stock` + `filePath`（不带 `/stock` 会 302） |
| `szse/real_search_page1.json` | `api/ras/projectrends/query?bizType=1&pageIndex=0&pageSize=5`（搜索参数是 `keywords`，`keyword` 会被忽略） |
| `szse/real_details_1004348.json` | `api/ras/projectrends/details?id=1004348`；下载地址 = `https://reportdocs.static.szse.cn` + `dfpth` |
