# 交易所接口样本

全部 JSON 都是 **真实录制样本**（2026-10-26 最终审查时从交易所公开接口录制），字段名、分页参数和
下载地址以它们为唯一依据。适配器单测直接用这些文件；负例在测试里深拷贝后删改字段构造，**不修改**
录制文件本身。`_note` 字段如果存在，适配器会忽略。

| 文件 | 请求 |
|---|---|
| `sse/real_search_moore.json` | `commonSoaQuery.do?sqlId=SH_XM_LB&stockAuditName=摩尔线程`（Referer: https://kcb.sse.com.cn/） |
| `sse/real_by_ref_2098.json` | `sqlId=SH_XM_LB&stockAuditNum=2098` |
| `sse/real_files_2098.json` | `sqlId=GP_COMMON_FILE_SEARCH&auditId=2098`；下载地址 = `https://static.sse.com.cn/stock` + `filePath`（不带 `/stock` 会 302） |
| `szse/real_search_page1.json` | `api/ras/projectrends/query?bizType=1&pageIndex=0&pageSize=5`（搜索参数是 `keywords`，`keyword` 会被忽略） |
| `szse/real_details_1004348.json` | `api/ras/projectrends/details?id=1004348`；下载地址 = `https://reportdocs.static.szse.cn` + `dfpth` |

旧的手写合成样本已在 T29 删除：它们按第三方仓库描述拼字段名，与真实接口不一致（SSE 没有
`companyFullName`/`board`，SZSE 没有 `auditst`/`jbzl`，搜索参数名也不对），导致 CI 全绿但连真实
接口就 502。流程教训见 `planning/decisions.md` X15：外部接口的测试样本必须是录制的真实响应。
