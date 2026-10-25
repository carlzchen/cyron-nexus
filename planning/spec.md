# Cyron Nexus 规格说明（spec）

> 企业关联关系图谱引擎：IPO 尽调隐性关联方核查 + 对公客户尽职调查（KYB / 受益所有人识别）
>
> 版本 v1.0（2026-10-25） · 状态：待用户审阅 · 路径：架构级（brainstorming → spec → plan → 拆任务 → DeepSeek 并行开发）

---

## 0. 一句话

尽调团队选定一家拟上市公司后，系统自动拉取招股书和历轮问询回复、抽取事实并逐字校验、补全工商信息、建立关联图谱，用**固定规则和图谱路径**找出未披露或可疑的关联关系，经人工复核后，按**中证协底稿目录**生成带证据和校验码的底稿包。

**核心原则（方案 A）：LLM 只抽取事实，不判断是否构成关联；判定由版本化的规则和图谱路径完成，每条结论都能追溯到原文页码。**

---

## 1. 背景与需求依据

### 1.1 真实问题

- 交易所问询函反复追问：主要客户、供应商与发行人及其股东、董监高之间是否存在关联关系或其他利益安排。
- 深交所《发行上市审核动态》2026 年第 1 期：一季度对 IPO 相关方纪律处分 8 次、自律监管措施 15 次；督导案例之一是发行人客户和供应商重叠、资金往来金额和日期相近，中介机构未充分核查。
- 绝味食品长期未把供应商认定为关联方，4 年超 5 亿元交易未按关联交易披露。
- 中证协正在修订《保荐人尽职调查》示范实践，细化股权穿透核查。
- 券商在自建同类系统（兴业证券银行流水智能审核、中信建投投行"看门人"平台、国泰海通 SMART 投行）。

### 1.2 官方底稿标准（直接作为输出规范）

- 中证协《证券公司首次公开发行股票并上市保荐业务工作底稿目录细则》（2022-06-17）：统一目录编号，不适用条目须注明"不适用"及原因且**不得删除目录项**；需报送文件校验码；数据标准化、结构化。
  - 本项目重点覆盖 **5-12 关联方及关联交易情况**（尤其 **5-12-14 是否存在尚未识别的关联方及其交易的核查**），以及 1-1-4、1-6-1/2/5/8/9、2-2-6-5、2-2-11-3、2-3-4-5、2-3-7-3。
- 《中国注册会计师审计准则第 1323 号——关联方》（2022 修订）第二十九条：底稿记录关联方名称、关联方关系性质、关联方交易类型和交易要素。
- 《受益所有人信息管理办法》（人民银行、市场监管总局，2024-11-01 施行）：对公客户受益所有人识别。

### 1.3 借鉴的开源项目

| 项目 | 借鉴 | 我们的改进 |
|---|---|---|
| prutxvi/footnote（印度 IPO 关联图谱） | 规则判定不让模型判断；引用逐字回页校验，未通过标 unverified 并保留显示；实体只按唯一编号合并；FakeLLM 测试 | 跨招股书多跳图谱；问询函 ground truth 评测；异步流水线；降级；本地微调模型；多租户 |
| kuaichengzhang/ipo-monitor | 沪深北港四所审核接口（SH_XM_LB、GP_COMMON_FILE_SEARCH、szse projectrends、bse infoResult、hkexnews） | 统一 Collector 接口 + 问询回复（szse `enquiryResponseAttachment`） |
| neo4j/neo4j-graphrag-python | SimpleKGPipeline：schema 约束抽取、剪枝、实体消解 | 作为抽取基线，与微调模型对比 |
| zhanglunet/qcc | 企查查官方 Agent MCP 的工具清单与工作流 | 纳入工商数据链，带额度管理和缓存 |
| thunlp/Chinese_NRE（FinRE） | 44 类中文金融关系标注 | 微调数据之一 |

---

## 2. 定位、场景与范围

### 2.1 定位

一个**企业关联关系图谱引擎**（股权穿透、实控人识别、多跳隐性关联、证据化判定），上面挂多个尽调场景的规则集和底稿模板。

### 2.2 场景

| 场景 | 用户 | 里程碑 |
|---|---|---|
| S1 A 股 IPO 隐性关联方核查（上交所、深交所、北交所） | 保荐机构、发行人律师、会计所 | M1–M2 |
| S1-HK 港股 IPO：14A 章关连人士核查 + 基石投资者独立性核查 | 港股保荐人、律师 | M3 |
| S2 对公客户尽职调查：受益所有人识别、集团客户关联识别 | 银行、支付机构 | M3–M4 |

PE/VC 投前尽调使用 S1 的通用能力和"通用尽调报告"模板。二级市场研究可以把它当财务质量排雷工具，但不是本项目的设计目标。

### 2.3 不做清单（v1 范围外）

1. 不给投资结论或投资建议。
2. 不做港股 IPO 认购操纵 / 募资回流监察（属于市场监察，用户是监管和券商合规，需要私有订单簿数据）。
3. 不做独立的招股书问答助手产品（市场已有 Wind Alice、问财、妙想、Kimi 等；与用户已有的 RAG 项目重复）。只做**案件内问答**。
4. 不爬取 qcc.com、天眼查网页，不绕过任何验证码或反爬措施；工商数据只走官方接口（企查查 Agent MCP / 开放平台）和公开披露。
5. 不处理银行流水、合同、走访记录等私有资料；底稿中对应条目标注"需人工补充"。
6. 不判定税务违法；信托、离岸结构只作为事实和结构呈现。
7. 不上云。开发和演示都在本机 docker compose；M4 的 K8s 部署到本机 Docker Desktop K8s。
8. 不做移动端；只支持桌面浏览器（Chrome 最新版）。
9. 不做 OCR 扫描件（只处理有文本层的 PDF；扫描件标记为"需 OCR，未处理"）。

---

## 3. 用户、租户与权限

### 3.1 租户与角色

- **租户** = 一家机构（如某券商投行部、某律所）。租户之间数据完全隔离（公开数据图谱除外，见 3.3）。
- **角色**（Keycloak realm role，RBAC）：

| 角色 | 能做什么 |
|---|---|
| `platform_admin` | 管理租户；查看全局系统健康；不能查看任何租户的项目内容 |
| `tenant_admin` | 管理本租户用户和项目组；配置规则阈值、降级开关（仅本租户可覆盖的部分）、底稿模板；查看本租户成本 |
| `analyst` | 新建尽调项目；查看本项目组项目；发起核查、查看红旗和证据、案件内问答、生成底稿草稿 |
| `reviewer` | 复核红旗和疑似同一人候选边（确认 / 驳回 / 备注）；批准底稿导出 |

### 3.2 ABAC（信息隔离墙）

由 OPA 判定，输入属性：`user.tenant_id`、`user.roles`、`user.project_groups`、`project.tenant_id`、`project.group_id`、`project.confidentiality`（`normal` / `restricted`）、`action`。

| 规则 | 说明 |
|---|---|
| P1 | 任何访问都要求 `user.tenant_id == project.tenant_id`（`platform_admin` 也不例外） |
| P2 | `analyst` 只能访问 `project.group_id ∈ user.project_groups` 的项目 |
| P3 | `reviewer` 可跨项目组访问本租户项目，但 `restricted` 项目必须显式加入该项目的复核人名单 |
| P4 | 底稿导出需要 `reviewer` 角色，且导出人必须在该项目的复核人名单内 |
| P5 | `tenant_admin` 可管理本租户所有项目的成员，但查看 `restricted` 项目内容同样需要在名单内 |

### 3.3 数据隔离

- Postgres：所有租户数据表带 `tenant_id`，启用行级安全（RLS），连接时 `SET app.tenant_id`。
- Neo4j：**公开事实图谱**（来自招股书、问询回复、工商数据的节点和边）全租户共享，`tenant_id = 'public'`；**租户私有内容**（复核结论、批注、确认后的疑似同一人边、私有项目标签）带 `tenant_id`，查询时只取 `public` + 本租户。
- MinIO：公开文档桶 `docs-public`；租户导出物桶 `exports-<tenant_id>`。

### 3.4 统一审计字段

所有业务表、Neo4j 私有节点/边、MongoDB 文档（如有）统一包含：`created_by`、`updated_by`、`created_at`、`updated_at`、`is_deleted`（0/1，软删除）。所有查询默认过滤 `is_deleted = 0`，由 repository 层统一实现，业务代码不得自行拼接。

---

## 4. 成功标准（v1 目标，按实测调整并如实报告）

| 编号 | 指标 | 目标 |
|---|---|---|
| SC-1 | 问询函关联关系 ground truth（约 20 家公司，含正负样本）上的召回率 | ≥ 70%；精确率如实报告 |
| SC-2 | 抽取事实的引用逐字校验通过率 | ≥ 95% |
| SC-3 | 事实抽取字段级 F1（10 份招股书约 200 条金标准） | DeepSeek ≥ 0.85；微调 Qwen3-1.7B 与 DeepSeek 差距 ≤ 10 个点 |
| SC-4 | 微调模型单篇抽取成本 | < DeepSeek 的 1/10 |
| SC-5 | 故障注入：逐个关闭 Neo4j、DeepSeek、reranker、企查查 MCP | 核查流程 100% 完成，结果正确标注降级等级 |
| SC-6 | 单份招股书（≤ 600 页）从采集到红旗清单 | ≤ 10 分钟（`core` profile，DeepSeek 可用时） |
| SC-7 | 底稿包 | 5-12 节全部目录项都存在（有内容或标注不适用/需人工补充及原因）；manifest 校验码可复验 |
| SC-8 | 权限 | ABAC P1–P5 每条都有自动化测试；跨租户读取 0 条 |

---

## 5. User Story 与验收标准

格式：作为<角色>，我想要<功能>，以便<价值>。验收标准为 Given / When / Then。

**US-01 新建尽调项目**
作为分析师，我想要从交易所审核项目列表里选择发行人并新建尽调项目，以便开始核查。
- AC1 Given 已登录的分析师属于项目组 G，When 搜索发行人名称并选择"新建项目"，Then 创建 `tenant_id`=本租户、`group_id`=G、状态 `created` 的项目，并自动触发采集。
- AC2 Given 同一租户已存在同一发行人的未删除项目，When 再次新建，Then 返回 409 并给出已有项目链接。

**US-02 自动采集文档**
作为分析师，我想要系统自动下载招股书各版本和每一轮问询函及回复，以便不用手工收集。
- AC1 Given 上交所/深交所/北交所/港交所的项目，When 采集完成，Then 每个文件记录来源 URL、文件类型（申报稿/上会稿/注册稿/问询函/回复/配发结果等）、发布日期、SHA-256，并存入 MinIO。
- AC2 Given 交易所接口返回 403 或超时，When 重试超过上限，Then 项目状态为 `partial`，界面显示缺失文件清单和失败原因，已下载的文件继续后续流程。
- AC3 采集并发对每个交易所 ≤ 4，带 Referer，遵守限流配置。

**US-03 解析与降级**
作为分析师，我想要 PDF 被解析成带页码的文本和表格，以便抽取和引用。
- AC1 Given MinerU 不可用，When 解析，Then 自动用 Docling，再不可用用 PyMuPDF；每页记录实际使用的解析器。
- AC2 Given 无文本层的扫描页，When 解析，Then 该页标记 `needs_ocr`，不抽取，在界面提示。

**US-04 事实抽取与引用校验**
作为分析师，我想要看到系统抽出的每条事实及其原文和页码，以便核对。
- AC1 Given 一份招股书，When 抽取完成，Then 每条事实有类型、字段、`doc_id`、页码、原文引用、校验状态（`verified` / `unverified`）、使用的模型。
- AC2 Given 引用原文在所标页码逐字找不到（规范化空白和全半角后），Then 状态为 `unverified`，界面显示但不参与规则判定。
- AC3 金额统一换算为人民币元或港元并保留原始单位文本（万元、亿元等）。

**US-05 工商补全**
作为分析师，我想要系统自动补全候选实体的工商信息，以便发现隐性关联。
- AC1 候选实体限定为：前五大客户和供应商、持股 ≥ 5% 的股东、实控人控制的企业、基石投资者、关联方清单中的企业。
- AC2 按工商数据链顺序取数（缓存 → 企查查 MCP → AKShare → GLEIF → 文档披露 → fixture），每条事实记录来源层和查询日期。
- AC3 Given 企查查当日额度用尽，When 补全，Then 跳过该层并标注"额度不足，已降级"，流程继续。
- AC4 同一实体 30 天内不重复调用付费/限额来源。

**US-06 关联图谱查看**
作为分析师，我想要以图的形式查看发行人一方与客户、供应商之间的关系，并点开任一条边看到原文证据，以便理解关联路径。
- AC1 图中每条边可点击，显示来源事实、页码高亮原文（或工商来源层及日期）。
- AC2 弱关系边（共同地址、共同联系方式、疑似同一人）用虚线区分显示。

**US-07 红旗清单**
作为分析师，我想要看到按严重度排序的红旗清单，每条标明命中的规则、路径和对应底稿编号，以便安排核查。
- AC1 每条红旗包含：规则 id 和版本、严重度、命中路径、路径上每条边的证据、对应中证协底稿编号、判定时的降级等级。
- AC2 同一规则对同一实体对只产生一条红旗（去重）。

**US-08 复核**
作为复核人，我想要逐条确认或驳回红旗和疑似同一人候选，以便形成有签字的结论。
- AC1 确认/驳回必须填写理由；记录复核人和时间；不可删除，只能追加新的复核意见。
- AC2 确认疑似同一人后，生成租户私有的 `SAME_PERSON` 边，并重新运行受影响的规则。
- AC3 LangGraph 流程在复核节点暂停（interrupt），复核完成后才能进入底稿生成。

**US-09 跨公司穿透**
作为分析师，我想要查询某个人或某家公司还和哪些发行人有关联，以便发现跨项目的关联。
- AC1 输入实体（统一社会信用代码或名称），返回 k 跳（默认 3，最大 5）内关联的发行人及路径。
- AC2 结果只包含公开图谱 + 本租户私有内容。

**US-10 底稿包生成**
作为复核人，我想要按中证协目录生成底稿包，以便归档。
- AC1 输出目录按官方编号排列；5-12 节全部条目存在；系统无法生成的条目标注"需人工补充"或"不适用"及原因。
- AC2 表格和关系图由程序生成；叙述部分（核查过程及结论说明）由 DeepAgents 生成，只能使用已确认的红旗和已校验的事实，引用再次逐字校验。
- AC3 包内 `manifest.json` 记录每个文件的 SHA-256；提供复验命令。
- AC4 未完成复核的项目不能导出（返回 409）。

**US-11 租户自定义底稿模板**
作为租户管理员，我想要上传本机构的 Word 模板并映射到系统数据，以便输出符合本机构格式。
- AC1 模板为 docx（docxtpl 占位符），映射为 YAML；上传时校验占位符都能解析，失败返回逐项错误。
- AC2 内置模板：`sac_ipo`（中证协）、`cicpa_1323`（审计）、`kyb_ubo`（银行）、`generic_dd`（通用尽调报告）。

**US-12 案件内问答**
作为分析师，我想要针对某个项目或某条红旗提问，以便快速理解依据。
- AC1 问题先做改写（指代消解）和主体识别（链接到图谱实体）；检索只在本项目文档和事实范围内（BM25 + bge-m3 dense，pgvector），经 bge-reranker-v2-m3 精排。
- AC2 每句回答带引用（文档、页码）；引用逐字校验失败的句子不输出。
- AC3 找不到证据时回答"在本项目资料中未找到依据"，不编造。

**US-13 SSO 登录**
作为任何用户，我想要通过机构统一登录进入系统。
- AC1 Keycloak OIDC（授权码 + PKCE）；gateway 校验 JWT 签名、过期、audience；token 中带 `tenant_id`、角色、项目组。
- AC2 token 过期返回 401，前端自动刷新；刷新失败跳转登录。

**US-14 信息隔离墙**
作为租户管理员，我想要分析师只能看到自己项目组的项目。
- AC1 3.2 的 P1–P5 每条都有正反测试用例。
- AC2 越权访问返回 403 并记录审计日志（不泄露项目是否存在：对无权项目统一返回 404）。

**US-15 降级与阈值配置**
作为租户管理员 / 平台管理员，我想要在不重启服务的情况下调整降级开关和规则阈值。
- AC1 Nacos 配置变更在 30 秒内生效；变更记录操作人和时间。
- AC2 降级等级 L0–L4（见 17.3）可手动设置，也会被熔断器自动触发。

**US-16 港股 14A 关连人士核查**
作为港股项目分析师，我想要按《上市规则》第 14A 章口径识别关连人士和关连交易。
- AC1 使用港股规则集 `hk_14a`，与 A 股规则集独立版本管理。

**US-17 基石投资者独立性核查**
作为港股项目分析师，我想要核查招股书点名的基石投资者与发行人、控股股东、董事、承销商之间是否存在关系。
- AC1 对每个基石投资者输出：是否发现路径、路径及证据；未发现时输出"在已获取的数据范围内未发现"，并列出已查询的数据层。

**US-18 受益所有人识别（KYB）**
作为银行合规人员，我想要输入一家企业，得到穿透后的受益所有人清单。
- AC1 穿透计算：每条持股路径比例相乘，同一最终自然人求和；≥ 25% 或存在实际控制（表决权委托、一致行动、协议控制）的列为受益所有人。
- AC2 存在环形持股时检测并截断，结果标注"存在交叉持股，比例为近似值"。
- AC3 输出 `kyb_ubo` 模板；公开数据中没有的字段（证件号码等）标注"待客户提供"。

**US-19 评测面板**
作为平台管理员，我想要查看评测结果，以便了解系统准确性。
- AC1 展示 SC-1 至 SC-4 的最新结果、历史趋势、每个错例的详情（期望 vs 实际）。

**US-20 系统健康看板**
作为平台管理员，我想要在 Grafana 看到系统健康状态和告警。
- AC1 指标：接口延迟和错误率、Celery 队列积压、各熔断器状态、各降级触发次数、企查查剩余额度、连接池。
- AC2 告警：额度 < 20%；任一熔断器打开 > 5 分钟；死信队列非空。

**US-21 限流**
作为平台，我想要按租户、用户、路由限流，以便保护系统和上游额度。
- AC1 超限返回 429 和 `Retry-After`；限额在 Nacos 配置。
- AC2 JMeter 测试计划验证：单租户超限被限、其他租户不受影响。

**US-22 操作留痕**
作为合规人员，我想要所有关键操作可追溯。
- AC1 新建项目、复核、导出、模板上传、配置变更都写审计日志（谁、何时、对什么、结果），不可删除。

---

## 6. Use Case

### UC-1 单公司核查（主流程）

1. 分析师新建项目（US-01）。
2. ingest 采集文档 → parse-worker 解析 → extract-worker 抽取并校验 → 实体消解 → registry 补全 → graph 建图（Celery 链，状态机推进）。
3. agent（LangGraph）调用 rules 跑规则 → 生成红旗 → **interrupt 等待复核**。
4. 复核人逐条复核 → 若确认疑似同一人，触发受影响规则重跑。
5. 复核完成 → DeepAgents 生成叙述部分 → 组装底稿包 → 复核人批准导出。

**异常流程**
- E1 某个交易所文件下载失败 → 项目进入 `partial`，其他文件继续；界面可单独重试。
- E2 DeepSeek 熔断 → 抽取切到本地 vLLM；结果标注 L3。
- E3 Neo4j 不可用 → 图谱查询改用 Postgres 边表快照（最多 2 跳）；红旗标注 L3。
- E4 任务重试超限 → 进入死信队列，界面显示，可手动重试。
- E5 复核人驳回所有红旗 → 底稿 5-12-14 各条目写入"经核查未发现"及复核理由。

### UC-2 跨公司穿透（US-09）

主流程：输入实体 → graph 服务路径查询 → 返回发行人列表和路径。
异常：实体名称有多个匹配 → 返回候选列表让用户选择，不自动选择。

### UC-3 KYB（US-18）

主流程：输入企业 → registry 补全股权链 → graph 穿透计算 → rules `kyb_ubo` → 输出受益所有人表。
异常：股权链中断（某一层查不到股东）→ 在中断处标注"数据缺失"，已计算部分照常输出，结论标注"不完整"。

---

## 7. 边界条件清单（交给 worker 的测试必须覆盖）

1. 同名不同人：两个发行人各有一名"张伟"董事 → 只生成 `POSSIBLY_SAME_PERSON`，不合并。
2. 公司更名：曾用名与现名 → 通过统一社会信用代码合并，别名表记录。
3. 简称与全称：招股书正文用简称（如"天岳先进"）→ 按招股书释义表映射全称。
4. 金额单位：万元、亿元、千元、港元、美元 → 统一换算，保留原文。
5. 持股比例：百分比文本、小数、"不足 1%"等 → 规范化；无法解析时为空并标注。
6. 环形持股：A 持 B、B 持 A → 穿透计算检测环并截断。
7. 自然人客户：前五大客户中有自然人 → 触发 14-4 规则。
8. 一页内多次出现同一引用：校验通过即可，记录第一次出现的位置。
9. 引用跨页：允许跨相邻两页拼接校验。
10. 问询回复轮次：首轮、二轮、三轮、审核中心意见落实函 → 按轮次和日期排序。
11. 空结果：规则未命中任何路径 → 底稿写"经核查未发现"，不写空白。
12. 分页越界、空列表、超长名称（> 200 字）、特殊字符（全角括号、生僻字）。
13. 并发：同一项目被重复触发核查 → Redis 锁保证只有一个流程在跑，第二次返回 409。
14. 权限：无权项目返回 404；token 过期 401；无角色 403。
15. 软删除：已删除项目不出现在列表、搜索和跨公司穿透结果中。

---

## 8. 系统架构

### 8.1 后端服务（8 个，Python 3.12，FastAPI；各自独立目录、独立 API）

| 服务 | 职责 | 主要技术 |
|---|---|---|
| `gateway` | 前端唯一入口；JWT 校验；租户上下文；调 OPA；入口限流；聚合各服务 | FastAPI、OIDC、OPA、Redis |
| `ingest` | 四所采集器（统一 `Collector` 接口）；文件入 MinIO | FastAPI、Celery、httpx |
| `parse-worker` | PDF → 页面文本、表格、页码；MinerU → Docling → PyMuPDF 降级 | Celery |
| `extract-worker` | 分章节固定字段抽取；引用逐字校验；实体消解 | Celery、LiteLLM、LangChain |
| `registry` | 工商数据链；额度管理；缓存 | FastAPI、MCP client、AKShare、GLEIF |
| `graph` | Neo4j 写入；穿透和路径查询 API；Postgres 边表降级 | FastAPI、Neo4j、Cypher |
| `rules` | 辖区规则集（`cn_ipo`、`hk_14a`、`hk_cornerstone`、`kyb_ubo`）；YAML 定义；确定性执行 | FastAPI |
| `agent` | LangGraph 核查流程（含 interrupt）；DeepAgents 写底稿叙述；案件内问答；底稿包组装 | LangGraph、DeepAgents、LangChain、docxtpl |

另有：`web`（React + Vite + TypeScript，关系图用 Cytoscape.js）、`eval`（离线评测，结果写库）、`finetune`（离线 MLX LoRA，不进 compose）、共享包 `nexus-common`（契约类型、审计字段 mixin、日志、熔断器、限流、Nacos 客户端）。

### 8.2 基础组件

| 组件 | 用途 |
|---|---|
| Postgres 16 + pgvector | 业务数据、事实、引用、复核、审计日志、案件内问答向量；RLS；Neo4j 降级用的边表快照 |
| Neo4j 5 | 关联图谱 |
| Redis 7 | 缓存、Celery result backend、限流令牌桶、额度计数、分布式锁、熔断器共享状态、案件内问答短期记忆 |
| RabbitMQ 3 | Celery broker；队列 `parse`、`extract`、`registry`、`graph`；死信队列 |
| MinIO | 文档和导出物；Langfuse 的 S3 |
| Keycloak | SSO（OIDC） |
| OPA | ABAC 策略 |
| Nacos | 降级开关、模型路由、规则阈值、限流额度（热更新） |
| Langfuse v3（含 ClickHouse） | LLM trace、成本、prompt 版本、评测记录 |
| Prometheus + Grafana | 系统指标、看板、告警 |

LangGraph 的持久 checkpoint 存 Postgres（`langgraph-checkpoint-postgres`），不引入 MongoDB。

### 8.3 本机原生进程（不进 Docker，因为容器内无法使用 Metal）

| 进程 | 用途 |
|---|---|
| vLLM（vllm-metal，MLX 后端） | 微调后的 Qwen3-1.7B（LoRA adapter），OpenAI 兼容接口，供 LiteLLM 路由 |
| `model-server`（FastAPI + FlagEmbedding，MPS） | `~/models/bge-m3` 的 dense/sparse 向量；`~/models/bge-reranker-v2-m3` 精排 |

容器通过 `host.docker.internal` 访问。

### 8.4 Compose profile（机器：M1 Pro，16GB 内存）

| Profile | 包含 |
|---|---|
| `core` | Postgres、Redis、RabbitMQ、MinIO、Neo4j、8 个服务、web |
| `auth` | Keycloak、OPA |
| `ops` | Nacos、Langfuse（含 ClickHouse）、Prometheus、Grafana |
| `full` | 以上全部（JVM 堆、ClickHouse 内存设上限） |
| `test` | 集成测试用的最小依赖（随机端口、独立库名） |

### 8.5 通信

- 同步：web → gateway → 各服务 REST；所有接口在 `contracts/openapi.yaml`；共享 Pydantic 类型在 `nexus-common`。
- 异步：长任务走 Celery 链（broker RabbitMQ）。
- Agent 调服务：LangGraph 节点通过 HTTP 工具调用 graph、rules、registry，不直连数据库。
- 企查查：registry 作为 MCP client 调用 `agent.qcc.com`。

---

## 9. 数据流与项目状态机

```
created → ingesting → parsing → extracting → enriching → graphing → ruling → reviewing → drafting → done
任何阶段可进入 partial（部分完成，可查看已完成部分）或 failed（不可继续，需人工处理）
```

1. **采集**：项目列表接口拿审核编号 → 文件列表接口拿文件 → 下载 → SHA-256 → MinIO → `documents` 表。
2. **解析**：逐页输出文本、表格（结构化单元格）、页码、解析器名称 → `pages`、`tables` 表；BM25 索引（jieba 分词）和 bge-m3 向量（案件内问答用）。
3. **抽取**：按章节路由（释义、股东、董监高、关联方、客户供应商、关联交易、基石投资者、问询回复中的核查结论）→ 固定 JSON schema → 引用校验 → `facts` 表。
4. **实体消解**：见第 12 节。
5. **工商补全**：只对候选实体（US-05 AC1）→ 工商数据链 → `registry_facts` 表。
6. **建图**：facts + registry_facts → Neo4j 节点和边（每条边带来源事实 id）→ 同步写 Postgres 边表快照。
7. **规则判定**：rules 服务对项目运行适用规则集 → `flags` 表。
8. **复核**：LangGraph interrupt → `reviews` 表。
9. **底稿**：组装底稿包 → MinIO `exports-<tenant>` → `exports` 表（含 manifest）。

---

## 10. 数据源与工商数据链

### 10.1 文档来源

| 来源 | 接口（以 ipo-monitor 实测为参考，开发时需重新验证） |
|---|---|
| 上交所（科创板、主板） | `query.sse.com.cn/commonSoaQuery.do?sqlId=SH_XM_LB`（项目列表）；`sqlId=GP_COMMON_FILE_SEARCH&auditId=`（文件，I0011/I0012/I0013）；`static.sse.com.cn` + filePath；必须带 Referer |
| 深交所（创业板、主板） | `www.szse.cn/api/ras/projectrends/query?bizType=1`；`details?id=`；`reportdocs.static.szse.cn` + dfpth；`enquiryResponseAttachment` 为问询回复；需 Referer 和 X-Requested-With |
| 北交所 | `POST www.bse.cn/projectNewsController/infoResult.do`、`infoDetailResult.do`；`destFilePath` |
| 港交所 | `www1.hkexnews.hk/ncms/json/eds/appactive_app_sehk_c.json`（申请版本/PHIP）；HKEXnews titleSearchServlet（公告，含配发结果）；`www1.hkexnews.hk/app/` + 路径 |

采集原则：每所并发 ≤ 4；请求间隔可配置；本地缓存，同一文件不重复下载；接口结构变化时采集器返回明确错误并在健康看板告警。

### 10.2 工商数据链（按优先级逐层取，取到即停，可配置跳过某层）

1. **缓存**：Postgres `registry_facts`（30 天有效）+ Redis 热缓存。
2. **企查查 Agent MCP**（`agent.qcc.com`，Bearer key 放 `.env`）：Redis 记录每日额度和每分钟次数；只查候选实体。
3. **AKShare**：仅已上市 A 股（十大股东、高管持股、股东协同）。
4. **GLEIF**：有 LEI 的实体的直接/最终母公司（港股、跨境）。
5. **文档披露**：招股书、问询回复中已披露的工商信息（永远可用）。
6. **fixture**：仅 CI 和离线开发。

每条工商事实记录 `provider`、`queried_at`、原始响应摘要（不存个人证件号码）。

---

## 11. 事实抽取

### 11.1 事实类型（固定 schema，由契约定义）

`shareholder`（名称、类型、持股数、比例、是否直接）、`officer`（姓名、职务、任期、兼职单位）、`subsidiary`、`disclosed_related_party`（名称、关系类型）、`top_customer` / `top_supplier`（名称、年度、金额、占比、是否自然人）、`related_transaction`（对方、类型、金额、年度、定价依据）、`concert_party` / `voting_proxy`、`trust_or_platform`（名称、委托人、受益人、持有比例）、`cornerstone_investor`（港股）、`inquiry_verification`（问询回复中中介机构对某实体的核查结论）、`alias`（释义表简称 ↔ 全称）。

### 11.2 校验

- 规范化（空白、全半角、换行）后在标注页逐字查找引用；允许跨相邻两页。
- 不通过 → `unverified`，显示但不参与规则。
- 每条事实记录模型名、prompt 版本（Langfuse）、抽取时间。

---

## 12. 实体消解

- 公司：仅当统一社会信用代码 / 港股公司编号 / LEI 一致时合并；别名表维护全称、简称、曾用名；仅名称相同而无编号时不合并，生成 `POSSIBLY_SAME_COMPANY` 候选。
- 人：同一发行人文档内按释义和上下文合并；**跨发行人不按姓名合并**，生成 `POSSIBLY_SAME_PERSON` 候选边，带置信度和依据（同一任职单位、相同出生年份、相同履历片段）；必须复核确认后转为租户私有 `SAME_PERSON`。

---

## 13. 图谱模型

- 节点：`Company`、`Person`、`Trust`、`Fund`、`Issuer`（`Company` 的标签扩展）、`Document`。
- 强关系：`HOLDS{ratio, shares, direct, as_of}`、`DIRECTOR_OF`、`SUPERVISOR_OF`、`EXECUTIVE_OF`、`LEGAL_REP_OF`、`CUSTOMER_OF{year, amount, share}`、`SUPPLIER_OF{year, amount, share}`、`ACTS_IN_CONCERT`、`VOTING_PROXY`、`FAMILY_OF{relation}`（仅有披露的）、`CONTROLS`（披露的实控关系）。
- 弱关系：`SAME_ADDRESS`、`SAME_CONTACT`、`POSSIBLY_SAME_PERSON{confidence}`、`POSSIBLY_SAME_COMPANY`。
- 私有：`SAME_PERSON`（复核确认后，带 `tenant_id`）。
- 每条边：`fact_ids[]`、`provider`、`as_of`、`tenant_id`（公开为 `public`）、审计字段。

---

## 14. 规则集

规则用 YAML 定义：`id`、`version`、`jurisdiction`、`description`、`cypher`（参数化）、`thresholds`、`severity`、`sac_refs`（对应中证协底稿编号）、`requires`（需要的事实类型，缺失时规则输出"数据不足"而不是"未发现"）。

### 14.1 `cn_ipo`（A 股）

| id | 规则 | 中证协编号 | 公开数据可行性 |
|---|---|---|---|
| CN-01 | 客户/供应商与发行人一方（股东、董监高、实控人及其控制企业）在 k 跳内存在强关系路径 | 5-12-14、2-2-11-3、2-3-7-3 | 可行 |
| CN-02 | 大额客户（收入占比 ≥ 阈值）且与发行人一方存在任意路径（含弱关系） | 5-12-14-1 | 可行 |
| CN-03 | 交易对象为自然人且金额 ≥ 阈值 | 5-12-14-4 | 可行 |
| CN-04 | 同一实体或其关联公司同时为客户和供应商 | 5-12-14-5 | 可行 |
| CN-05 | 报告期内关联方注销或转让，且转让后仍有交易 | 5-12-13、5-12-14-6 | 可行（依赖工商数据） |
| CN-06 | 新成立大客户：成立不足 1 年即开始交易且占比 ≥ 阈值 | 5-12-14-1 | 可行（依赖工商数据） |
| CN-07 | 前员工或其近亲属（有披露）持股/任职于客户或供应商 | 5-12-14 | 部分可行 |
| CN-08 | 共同地址或联系方式（弱，低严重度） | 5-12-14 | 可行 |
| CN-09 | 股东之间存在未披露的关联或一致行动迹象 | 1-6-9 | 可行 |
| CN-10 | 高管在关联方任职或领薪 | 5-12-4 | 可行 |
| CN-11 | 委托持股、信托持股、持股平台结构 | 1-1-4 | 可行 |
| — | 临近资产负债表日的大额低频交易 | 5-12-14-2 | **不可行**（需逐笔交易），底稿标注 |
| — | 商业条款明显异常 | 5-12-14-3 | **不可行**（需合同），底稿标注 |

### 14.2 `hk_14a`（港股关连人士）

按《上市规则》第 14A 章口径识别关连人士，再检查招股书"关连交易"章节是否完整披露：

| id | 规则 |
|---|---|
| HK-01 | 交易对手是发行人或其附属公司的董事、最高行政人员、监事，或过去 12 个月内曾任董事 |
| HK-02 | 交易对手是主要股东（有权行使或控制 ≥ 10% 表决权） |
| HK-03 | 交易对手是 HK-01/HK-02 人士的联系人：其直接或间接持股 ≥ 30% 的受控公司及其附属公司；有披露的家族成员 |
| HK-04 | 交易对手是关连附属公司：关连人士在发行人某附属公司股东大会可行使 ≥ 10% 表决权 |
| HK-05 | 按 HK-01～HK-04 构成关连人士，但该交易未在招股书"关连交易"章节披露（高严重度） |

阈值（10%、30%、12 个月）放在规则 YAML 的 `thresholds`，可配置。

### 14.3 `hk_cornerstone`

HKC-01：基石投资者与发行人、控股股东、董事、承销团成员之间存在路径；未发现时列出已查询的数据层。

### 14.4 `kyb_ubo`

KYB-01：穿透持股（路径比例相乘、同一自然人求和）≥ 25%；KYB-02：实际控制（表决权委托、一致行动、协议控制）；KYB-03：无法识别时按办法规定的兜底规则（高级管理人员）列出，并标注。

---

## 15. 底稿生成

- 模板 = docx（docxtpl 占位符）+ 映射 YAML（目录编号 → 数据查询/规则 → 输出格式）。内置 `sac_ipo`、`cicpa_1323`、`kyb_ubo`、`generic_dd`；租户可上传自定义模板。
- 底稿包结构：

```
<项目名>_<日期>/
  00_目录.docx                 按官方编号；每项标注 已生成 / 需人工补充 / 不适用（及原因）
  5-12-1-1_关联方关系图表.docx  关系图（PNG，程序生成）+ 关联方清单表
  5-12-1-2_主要关联方工商资料.xlsx
  5-12-14_未识别关联方核查.docx  6 个子项逐项：方法、范围、命中情况、复核结论；不可行项写明原因
  ...
  evidence/                    原文引用页截图
  manifest.json                每个文件的 SHA-256、生成时间、模板版本、规则集版本、降级等级
```

- 表格和图由程序生成，不经过 LLM；叙述部分由 DeepAgents 生成，输入只限已确认红旗和已校验事实，输出引用再次逐字校验，不通过的句子删除并记录。

---

## 16. 案件内问答

问题改写（结合本次会话上下文指代消解）→ 主体识别（链接图谱实体）→ 路由：事实型优先图谱和结构化事实；描述型走混合检索（BM25 + bge-m3 dense，范围限本项目）→ RRF 融合 → bge-reranker-v2-m3 → 生成带引用回答 → 逐字校验。会话短期记忆存 Redis（TTL 24 小时），问答记录（问题、回答、引用）存 Postgres。不做 HyDE。

---

## 17. 可靠性

### 17.1 限流

- 入口：gateway 用 Redis + Lua 令牌桶，按租户、用户、路由三维度；超限 429 + `Retry-After`。
- 出口：DeepSeek（RPM/TPM）、企查查 MCP（每日额度、每分钟次数）、交易所（并发 ≤ 4）、Celery 队列 `rate_limit`。

### 17.2 熔断与隔离

- 每个外部依赖一个 pybreaker 熔断器（DeepSeek、vLLM、Neo4j、reranker/model-server、企查查 MCP、MinerU），状态存 Redis 共享；`fail_max` 和 `reset_timeout` 在 Nacos 配置；半开试探。
- 舱壁：每个依赖独立 Celery 队列和并发数。
- 超时优先于重试；重试有预算（指数退避，上限次数）。

### 17.3 降级等级

| 等级 | 内容 | 触发 |
|---|---|---|
| L0 | 正常 | — |
| L1 | 案件内问答关闭 reranker，只用 RRF | reranker 熔断或手动 |
| L2 | 工商数据链跳过企查查（额度或熔断） | 自动 / 手动 |
| L3 | 抽取改用本地 vLLM；图谱查询改用 Postgres 边表（≤ 2 跳） | DeepSeek 或 Neo4j 熔断 |
| L4 | 暂停生成类功能（底稿叙述、问答），只提供已有结果和规则判定 | 本地和云端模型都不可用 |

每条红旗、每份底稿记录生成时的降级等级。

### 17.4 幂等与重试

- 任务 key = `project_id + step + input_hash + version`；Redis 锁；重跑覆盖不重复。
- 重试超限 → RabbitMQ 死信队列 → 界面显示 → 手动重试。

---

## 18. 安全与隐私

- Keycloak OIDC；gateway 校验 JWT；服务间调用带内部服务 token（client credentials）。
- OPA 策略文件随代码版本化，有单测（`opa test`）。
- Postgres RLS；Neo4j 查询强制 `tenant_id IN ['public', $tenant]`。
- 不存身份证号、手机号；日志脱敏过滤器（正则 + 白名单字段）。
- 密钥只放 `.env`（不进 git）；仓库提供 `.env.example`。

---

## 19. 可观测性

- loguru：接管 uvicorn、Celery、LangChain 的标准 logging；JSON 输出；字段 `trace_id`（与 Langfuse 同一个）、`tenant_id`、`project_id`、`task_id`；脱敏过滤器。
- Langfuse：所有 LLM 调用的 trace、token、成本、prompt 版本。
- Prometheus：US-20 的指标；Grafana 看板和告警规则随代码提交（provisioning）。

---

## 20. 模型

| 用途 | 主路由 | 降级 |
|---|---|---|
| 事实抽取 | DeepSeek（`deepseek-flash`，经 LiteLLM） | 本地 vLLM 微调 Qwen3-1.7B → 规则/正则（股东表、董监高表） |
| 底稿叙述、问答 | DeepSeek | 本地 vLLM → L4 暂停 |
| 向量 | model-server bge-m3 | 仅 BM25 |
| 精排 | model-server bge-reranker-v2-m3 | 只用 RRF |

微调：MLX QLoRA，底座用本机已有的 `mlx-community/Qwen3-1.7B-4bit`（16GB 内存下训练和推理都更稳；vLLM 服务时加载同一个 4bit 底座 + LoRA adapter，避免训练和推理量化不一致）；数据 = DeepSeek 在招股书上的抽取结果（经引用校验通过且人工抽检）+ FinRE 中与持股、交易相关的关系类型；训练和评测数据严格按公司划分，不交叉。

---

## 21. 评测

| 评测 | 数据 | 指标 |
|---|---|---|
| E1 关联方识别 | 约 20 家有问询回复的公司；正样本 = 问询追问且回复确认存在关联/其他利益安排；负样本 = 问询追问且经核查排除 | 召回率、精确率 |
| E2 事实抽取 | 10 份招股书约 200 条人工金标准 | 字段级 P/R/F1、引用校验通过率 |
| E3 实体消解 | 抽样 100 对 | 两两精确率、召回率 |
| E4 抽取模型对比 | E2 同一数据 | 微调 Qwen3-1.7B vs DeepSeek vs SimpleKGPipeline：F1、单篇成本、延迟 |
| E5 港股基石 | 20 份港股招股书 | 逐条人工核对 |
| E6 KYB | 合成股权结构（已知答案）+ GLEIF 真实样本 | 准确率 |
| E7 降级 | 故障注入脚本 | 完成率、降级标注正确率 |
| E8 限流 | JMeter 测试计划 | 429 按租户正确触发 |

**局限（写入 README）**：问询函点名的只是监管关注到的关联，不等于全部真实关联；召回率的含义是"对监管关注点的召回"。公开数据无法覆盖银行流水，深交所督导案例那类靠流水发现的问题本系统发现不了。

---

## 22. 测试策略

- TDD：每个任务先写失败测试。
- 不依赖外部服务：FakeLLM、fixture registry provider、录制的交易所接口响应（不联网）。
- 契约测试：schemathesis 对 `contracts/openapi.yaml`。
- 解析器 golden file：3 份样本 PDF。
- 规则单测：每条规则一个最小合成图（命中 + 不命中）。
- 权限：OPA `opa test` + gateway 层 P1–P5 正反用例。
- 集成测试：compose `test` profile，随机端口、按目录生成库名，可多个 worker 并行。
- CI（GitHub Actions）：ruff、mypy、单测、契约测试、前端 lint/build；集成测试本地跑。

---

## 23. 非功能需求

| 类别 | 要求 |
|---|---|
| 性能 | SC-6；图谱 3 跳查询 p95 < 2 秒（≤ 100 家发行人规模）；页面接口 p95 < 500 ms（不含 LLM） |
| 资源 | `core` profile 常驻内存 ≤ 8GB；`full` ≤ 13GB（Docker VM 上限）；本机模型进程另计 |
| 可用性 | 任一外部依赖不可用时核查流程仍可完成（SC-5） |
| 可维护性 | 每个服务独立目录、README、单测；规则和模板版本化 |
| 可审计 | 所有结论可追溯到原文或工商来源；关键操作审计日志不可删除 |
| 合规 | 只使用公开披露和官方接口；遵守限流；不存个人证件信息 |

---

## 24. 里程碑

| 里程碑 | 内容 | 产出 |
|---|---|---|
| M1（约第 1–2 周） | 上交所、深交所采集；解析降级；抽取与引用校验；实体消解；文档披露 + fixture 工商层；Neo4j 建图；`cn_ipo` 规则 CN-01～CN-04、CN-08～CN-11；LangGraph 流程 + 复核；React 基础界面（项目、红旗、证据、图谱）；Celery/RabbitMQ/Redis；Langfuse；loguru | 可演示、可写进简历的版本 |
| M2（约第 3–4 周） | Keycloak SSO、多租户、RLS、OPA ABAC；北交所；企查查 MCP、AKShare 层；CN-05～CN-07；跨公司穿透；底稿包（`sac_ipo`、`cicpa_1323`）+ manifest；租户自定义模板；E1、E2 评测 | 企业级能力 + 第一批评测数字 |
| M3（约第 5 周） | 港股采集；`hk_14a`、`hk_cornerstone`；GLEIF 层；`kyb_ubo` + 模板；Nacos 降级开关；熔断、限流、故障注入；Prometheus/Grafana；案件内问答；E5–E8 | 工程深度 |
| M4（约第 6 周） | 微调抽取模型 + vllm-metal 部署；E3、E4；评测面板；K8s（Docker Desktop）+ Kuboard 部署 `core` + `auth` | 简历成果段数字 |

工期为初估；人天在实施计划和项目管理 Excel 中按三点估算（PERT）细化。

---

## 25. 风险

| 风险 | 概率 | 影响 | 应对 |
|---|---|---|---|
| 交易所接口结构变化或封 IP | 中 | 高 | 采集器隔离 + 录制响应用于测试 + 限速 + 健康告警 |
| 企查查 MCP 免费期已结束 | 中 | 中 | 工商数据链其余各层可用；开放平台 20 次测试调用；fixture |
| 16GB 内存不足 | 高 | 中 | compose profile；JVM/ClickHouse 限额；本机模型按需启动 |
| 招股书表格解析质量差 | 中 | 高 | 解析降级链 + 释义表映射 + 抽取后引用校验兜底 |
| ground truth 整理耗时 | 高 | 中 | 先 10 家跑通流程，再扩到 20 家 |
| vllm-metal 在 M1 上有兼容问题 | 中 | 低 | 降级到 DeepSeek；或用 `mlx_lm.server` 作为替代服务进程 |
| DeepSeek worker 理解偏差 | 中 | 中 | 契约先行、任务描述写到字段级、TDD、门禁返工 |
| 范围持续扩大 | 高 | 高 | 变更必须写进变更日志并重新估算；M1 冻结范围 |

---

## 26. 设计决策记录

| # | 决策 | 原因 | 被否决的方案 |
|---|---|---|---|
| D1 | 方案 A：LLM 只抽取，规则判定 | 可解释、可审计、可评测 | Agent 端到端判断（不可复现） |
| D2 | 独立仓库，复用 Cyron Veritas 的招股书解析思路 | 架构差异大，简历上可单独讲 | 作为 Cyron Veritas 模块 |
| D3 | 工商数据走企查查官方 MCP + 公开数据链 | 合法、稳定、可写进简历 | 爬 qcc.com（失效、封号、验证码） |
| D4 | 不做招股书问答助手产品 | 市场饱和，与已有 RAG 项目重复 | 项目 2 |
| D5 | 不做认购操纵监察 | 不属于尽调工作流，缺订单簿数据 | 作为场景 3 |
| D6 | 向量用 pgvector，不引入 Milvus | 检索范围限于单个项目文档，规模小 | Milvus 多路召回 |
| D7 | 不引入 MongoDB、Airflow | 没有真实需求（会话短、尽调按项目临时发起） | 会话归档入 Mongo；Airflow 定时采集 |
| D8 | 不做 HyDE | 假设答案可能编造，事实型问题会被带偏 | 问答链路加 HyDE |
| D9 | 本机原生运行 vLLM 和 model-server | Docker 在 Mac 上不能用 Metal | 模型进容器（只能 CPU） |
| D10 | 底稿按中证协官方目录 + 租户自定义模板 | 官方统一编号，各家格式不同 | 自定义一套底稿结构 |
| D11 | 跨发行人人员不按姓名合并，生成候选边交人工确认 | 重名普遍，错误合并比漏掉更危险 | 按姓名自动合并 |
| D12 | 港股只做 14A + 基石独立性 | 属于尽调，数据公开可得 | 操纵预警 |
| D13 | 直接在 Claude Code 中运行 `pipe.py` 和 git，不装 agent-runner | 本机原生环境，无需沙箱中转 | 按 skill 默认安装 agent-runner |

---

## 27. 参考资料

- 深交所发行上市审核动态 2026 年第 1 期：https://case.maoyanqing.com/ilru/szse/202601.html
- 证券公司首次公开发行股票并上市保荐业务工作底稿目录细则：https://www.fadada.com/notice/detail-16330.html
- 证监会《证券发行上市保荐业务工作底稿指引》：https://www.csrc.gov.cn/csrc/c101802/c1004902/content.shtml
- 审计准则第 1323 号——关联方（2022 修订）：https://www.cicpa.org.cn/ztzl1/Professional_standards/xxzztx/zyzz/sjzz/202105/P020240412542121232262.pdf
- prutxvi/footnote：https://github.com/prutxvi/footnote
- kuaichengzhang/ipo-monitor：https://github.com/kuaichengzhang/ipo-monitor
- neo4j/neo4j-graphrag-python：https://github.com/neo4j/neo4j-graphrag-python
- zhanglunet/qcc：https://github.com/zhanglunet/qcc
- thunlp/Chinese_NRE（FinRE）：https://github.com/thunlp/Chinese_NRE
- vllm-metal：https://github.com/vllm-project/vllm-metal
- GLEIF Level 2：https://www.gleif.org/en/lei-data/access-and-use-lei-data/level-2-data-who-owns-whom
- AKShare：https://akshare.akfamily.xyz/data/stock/stock.html
