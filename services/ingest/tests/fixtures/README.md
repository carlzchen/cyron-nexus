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
