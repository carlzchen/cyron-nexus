# 北交所（BSE）接口样本

全部文件是 **2026-10-26 从 `www.bse.cn` 公开接口录制的真实响应**（T30 录制）。适配器单测以它们为唯一依据；
负例在测试里深拷贝后删改字段构造，**不修改**录制文件本身。

## 录制方式与参数

两个接口都是 `POST` + `application/x-www-form-urlencoded`，且**必须同时带**下面三个头：
`X-Requested-With: XMLHttpRequest`、`Referer: https://www.bse.cn/projectNews/projectNews.html`、
浏览器 `User-Agent`。缺 `X-Requested-With` 直接 `403 Forbidden`（nginx 返回 HTML，不是 JSON）。

| 文件 | 请求 |
|---|---|
| `real_search_wanda.json` | `POST https://www.bse.cn/projectNewsController/infoResult.do`，body `page=0&pageSize=5&keyword=万达` |
| `real_files_477.json` | `POST https://www.bse.cn/projectNewsController/infoDetailResult.do`，body `id=477`（477 = 江苏万达特种轴承股份有限公司，审核编号 GF2023110003） |

## 与第三方仓库描述不一致的地方（实测，T29 教训）

- **搜索参数是 `keyword`**，不是 `companyName`/`stockName`/`name`：后三者被服务端忽略，返回全量 874 条
  （`totalElements`），只有 `keyword` 生效。
- 响应体包在 **JSONP 外衣** `null(...)` 里（不是标准 JSON，也不带 callback 名）。录制文件已剥掉 `null(` 与结尾的
  `)`，内容逐字未改。
- 项目列表字段：`listInfo.content[]`，含 `id`（详情接口的主键，不是 `itemNo`）、`itemNo`（GF 编号）、
  `companyName`（全称）、`stockName`（简称）、`stockCode`、`status`（`P07` 等审核状态码）、`sponsorOrg`、
  `lawyerOrg`、`accountingOrg`、`receiveDate`/`updateDate`（Jackson 序列化的 `java.util.Date`，字段是
  `time` 毫秒 + `year` 从 1900 起算；**不要**把它当 ISO 字符串解析）。
- 详情接口 `infoDetailResult.do` 只接受 `id`；传 `itemNo` 或 `companyId` 返回 `[{}]`（空对象），不是 404。
- 详情响应结构是 `[{"xxgkInfo": {<材料类型>: {"SYG": [...], "BHG": [...], "SBG": [...]}}, "wxhfhInfo": [...],
  "hyggjgInfo": [...], "hztzInfo": [...]}]`：
  - `xxgkInfo` 的键是材料类型：`GPFXBJS` 发行保荐书、`SJBG` 审计报告、`FYYJS` 法律意见书、
    `GPZJXCGPTJS` 募集资金运用、`GPFXSMS` 发行保荐书（上市保荐书另见 `QT`）；`QT` 为其他。
  - 二级键是版本：`SYG` 上会稿、`BHG` 注册稿、`SBG` 申报稿。
  - 每条文件的下载地址 = `https://www.bse.cn` + `destFilePath`（如
    `/disclosure/2024/2024-01-12/1705055529_532512.pdf`），发布日期在 `publishDate`（`YYYY-MM-DD`），
    标题在 `disclosureTitle`。
  - `wxhfhInfo` 是问询与回复（`disclosureType` 区分），`hyggjgInfo` 是上市委会议结果公告。
- 招股说明书本身出现在 `xxgkInfo.GPFXBJS` 之外还有独立的 `GPFXSMS`（说明书），采集器必须按
  `disclosureTitle` 里的"招股说明书"关键词归类，不能只按键名。

## 覆盖率

只录了 1 个项目的详情（477）。其他项目按同样结构走，字段没有项目特异性；如后续接口改版，
重新录制并**替换**这些文件，而不是手写。
