# M2–M4 实施计划（T30 规划者委托）

> 依据：`planning/spec.md` §24（M2/M3/M4）、`planning/architecture.md`、`planning/data-model.md`、
> `planning/data-model-m2m4.md`、`contracts/`（本次新增/修改的契约）。
> 任务清单：`planning/tasks-m2m4.yaml`（37 个任务，T31–T67）。本文件给每个任务的文件、接口和必须的测试。

## 0. 本次提交改了什么（worker 开工前必读）

| 类别 | 文件 | 内容 |
|---|---|---|
| 迁移 | `db/migrations/0002_m2m4.up.sql` / `.down.sql` | 13 张新表 + 11 张表的列/CHECK 变更；RLS、触发器、授权；down 完整回滚 |
| 数据模型 | `planning/data-model-m2m4.md` | 新表的语义、索引、状态、并发方案 |
| 对外 API | `contracts/openapi.yaml` | 28 条新路径、18 个新错误码、所有新 schema；`FactKind` +4 值 |
| 内部 API | `contracts/internal.yaml` | 12 条新路径（ingest/registry/graph/rules/vault/agent） |
| Celery | `contracts/tasks.yaml` | 5 个新任务；`parse.parse_document` 返回 3 个可选字段（version 不变） |
| 类型 | `contracts/types/facts.schema.json`、`llm/extraction.schema.json`、`ruleset.schema.json` | 4 个新事实类型；7 个新 executor；11 个新实体集合；7 个 params 定义 |
| 规则集 | `contracts/rulesets/*.yaml` | 新增 `cn_private`、`hk_14a`、`hk_cornerstone`、`kyb_ubo`；`cn_ipo` **仍是 1.0.0**——CN-05～07 与它们的 `counterparty_condition` 执行器必须由 **T37 同批**加进去（见「已知缺口 3c」） |
| 分阶段 | `contracts/openapi.yaml` 的 `FactKind` | **仍只有 14 个 M1 类型**：4 个新类型已写进 `facts.schema.json` / `extraction.schema.json` / 0002 的 CHECK，但 openapi 枚举要等 **T67** 与两个 web 标签表（`Record<FactKind, string>`）一起扩，否则 `tsc` 直接失败（T30 不能改那两个 M1 页面） |
| 生成物 | `contracts/python/.../generated/*.py`、`contracts/ts/api.d.ts` | `make contracts` 重新生成并提交 |
| 真实样本 | `services/{ingest,registry}/tests/fixtures/{bse,hkex,gleif,akshare}/` | 2026-10-26 录制的真实响应 + README（URL、参数、坑、没录到的原因） |
| 契约测试 | `contracts/tests/test_m2m4_contracts.py` | 规则集 schema、任务字段/不重叠/覆盖、迁移对称性、生成物、fixture |

### 已知缺口（规划者必须在合并 T30 时补，不是 worker 能改的）

1. **`nexus_common.errors.ErrorCode` 需要同步 18 个新码**（T31 的验收 AC2）。在 T31 合并前，
   `packages/nexus-common/tests/unit/test_planner_error_codes.py::test_error_codes_match_contract` 会红：
   契约先加、代码后同步是任务条目明示的顺序（"错误码新增后，nexus_common.errors 的同步由规划者做"）。
   最小补丁：在 `ErrorCode` 的字面量末尾追加 18 行（EXPORT_NOT_FOUND、EXPORT_NOT_READY、TEMPLATE_NOT_FOUND、
   TEMPLATE_INVALID、UPLOAD_NOT_FOUND、UNSUPPORTED_FILE_TYPE、FILE_TOO_LARGE、BANK_IMPORT_NOT_FOUND、
   BANK_MAPPING_NOT_FOUND、INVALID_BANK_MAPPING、INVALID_BANK_IMPORT_STATE、QA_SESSION_NOT_FOUND、
   MODEL_VERSION_NOT_FOUND、MODEL_UNAVAILABLE、EVAL_RUN_NOT_FOUND、EVAL_RUNNING、REVIEW_INCOMPLETE、
   CONFIG_KEY_UNKNOWN），并在 `DEFAULT_STATUS` 补 `TEMPLATE_INVALID: 422`、`UNSUPPORTED_FILE_TYPE: 415`、
   `FILE_TOO_LARGE: 413`、`INVALID_BANK_MAPPING: 422`、`INVALID_BANK_IMPORT_STATE: 409`、
   `MODEL_UNAVAILABLE: 503`、`EVAL_RUNNING: 409`、`REVIEW_INCOMPLETE: 409`、`CONFIG_KEY_UNKNOWN: 400`
   （`*_NOT_FOUND` 由 `NexusError` 的后缀默认 404 覆盖）。
   新码与 HTTP 状态的对应：
   `EXPORT_NOT_FOUND` 404、`EXPORT_NOT_READY` 409、`TEMPLATE_NOT_FOUND` 404、`TEMPLATE_INVALID` 422、
   `UPLOAD_NOT_FOUND` 404、`UNSUPPORTED_FILE_TYPE` 415、`FILE_TOO_LARGE` 413、
   `BANK_IMPORT_NOT_FOUND` 404、`BANK_MAPPING_NOT_FOUND` 404、`INVALID_BANK_MAPPING` 422、
   `INVALID_BANK_IMPORT_STATE` 409、`QA_SESSION_NOT_FOUND` 404、`MODEL_VERSION_NOT_FOUND` 404、
   `MODEL_UNAVAILABLE` 503、`EVAL_RUN_NOT_FOUND` 404、`EVAL_RUNNING` 409、`REVIEW_INCOMPLETE` 409、
   `CONFIG_KEY_UNKNOWN` 400。
2. **`make ci` 不收集 `contracts/`**：`PY_DIRS := packages services native tests`。本任务的契约测试放在
   `contracts/tests/`（任务条目指定），需要把 `contracts` 加进 `Makefile` 的 `PY_DIRS`（以及 ruff 的目录）
   才会在门禁里跑。加之前请手动跑一次：
   `uv run --all-packages --frozen pytest contracts/tests/test_m2m4_contracts.py`。
2b. **`services/gateway/tests/unit/test_planner_openapi.py::test_gateway_routes_equal_contract_operations`
   在 T59 合并前是红的**（它要求 gateway 的已注册路由与契约**完全相等**，而 T30 只是先把 M2–M4 的 28 条路由
   写进契约）。T59 的 AC1 就是让这条转绿（逐条挂 router）。如果规划者希望 T30 单独就能过门禁，
   最小改法（一行）：删掉 `assert want - have == set()`，保留 `assert have - want == set()`（gateway 不得serve
   契约之外的路径）；反向的"契约每条都有实现"由 T59 的 `test_m2m4_routes.py::test_every_contract_operation_id_mounted`
   接回。或者直接把 `want` 限定为 M1 的 27 条路径。T30 不改受保护文件，故未动。
2c. **`cn_ipo` 升到 1.1.0 会让 M1 的两个规则测试先红**：
   `services/rules/tests/unit/test_loader.py::test_loads_the_cn_ipo_rule_set_in_yaml_order` 与
   `services/rules/tests/integration/test_runs_api.py::test_ac4_list_rulesets_returns_cn_ipo_1_0_0_with_eight_rules`
   断言 `1.0.0` 与 8 条规则。两个文件已划进 **T37 的 owned_paths**（AC7：改成 1.1.0 / 11 条规则，语义不变）。
   另外，T30 合并后到 T37 合并前，rules 服务运行 cn_ipo 会在 CN-05～CN-07 上抛
   `ValueError: unknown executor`（执行期，不是启动期）——建议 T30 与 T37 同批合并。
3. **AKShare 依赖**：`akshare` 不在 `uv.lock`，M2 的 AKShare 层改为直接调用 AKShare 同源的公开接口
   （`datacenter-web.eastmoney.com`，fixture 是该接口的真实响应）。不新增依赖；若以后加 akshare，
   只换 `providers/akshare.py` 内部实现。
3b. **`FactKind` 分阶段**：4 个新事实类型已在 `types/facts.schema.json`、`types/llm/extraction.schema.json`、
   0002 的 CHECK 里定稿，但 `contracts/openapi.yaml` 的 `FactKind` **仍是 14 个 M1 类型**——M1 的两个页面用
   `Record<Schemas["FactKind"], string>` 做标签表（`web/src/pages/facts/index.tsx`、`web/src/pages/graph/elements.ts`），
   枚举一扩 `tsc` 就报 TS2739，而这两个文件不在 T30 的路径里。**T67**（`planner_delegate`）一次性改
   openapi + 生成物 + 两张标签表 + 清空 `contracts/tests/test_m2m4_contracts.py` 的 `STAGED_FACT_KINDS`。
   在那之前，M3 的私有资料抽取（T54）、KYB（T57）、gateway 过滤（T59）、港股抽取（T66）都 depends_on T67。
3c. **`cn_ipo` 1.1.0 与执行器同批（不能提前）**：T30 没有改 `contracts/rulesets/cn_ipo.yaml`。原因有两个，
   都是合并即坏：
   ① 1.1.0 的 CN-05～07 用的是新 executor `counterparty_condition`，现有 rules 引擎不认识，
   `POST /internal/rules/runs` 会抛 `unknown executor` → M1 的 e2e 与 2 个集成测试直接红；
   ② 5 个 M1 断言硬编码 `cn_ipo` 是 1.0.0 / 8 条规则（`test_loader.py`、`test_runs_api.py` 两处、
   `test_review_api.py::test_latest_rule_run_returns_coverage`）。
   所以 **T37** 一次性做三件事：实现 7 个 executor、把 cn_ipo 升 1.1.0 加 CN-05～07（YAML 逐字写在任务描述里）、
   同步那 5 个断言。T37 因此标 `planner_delegate: true` 并拥有 `contracts/rulesets/cn_ipo.yaml`。
   契约测试守着这个顺序：`test_cn_ipo_rules_are_staged_with_their_executor`（1.0.0 时不得出现新 executor，
   且分阶段的规则必须写在 T37 的任务里；升到 1.1.0 后必须 11 条）。
4. **vLLM / Docker Desktop K8s / LoRA 训练**需要用户本人操作（安装 `vllm-metal`、启用 K8s、跑训练）。
   对应任务都有降级路径，**没有这些条件也能用 fake 测试通过**。

## 1. 波次与依赖

| wave | 任务 | 为什么在这一波 |
|---|---|---|
| 7（21） | T31–T49、T65、T67 | 契约/迁移/fixture 已在本分支定稿；这些任务互不依赖，前端只用 MSW + 已生成的 TS 类型 |
| 8（15） | T50–T62、T64、T66 | 都要用 T31 的 ORM 模型/配置/错误码（或 T32/T36/T37/T38/T39/T40 的产出）。同一服务的 `app.py`/`tasks.py` 只归一个任务，其余任务只新增文件、测试里自建 FastAPI app 挂 router |
| 9（1） | T63 | agent 的 `app.py` + `tasks.py` 注册，必须等 T56/T61/T62 的模块存在 |

依赖图（只列跨任务的真依赖）：

```
T31 ─┬─> T50 (opa_url)          T32 ─> T50/T59/T62
     ├─> T51..T62（模型/错误码）
     └─> T64
T65 ─> T50/T52/T58/T61/T63（新任务的路由与熔断器名）
T67 ─> T54/T57/T59/T66（FactKind 扩到 18 个后，这四个任务才能产出/读取新类型）
T36 ─> T60（hkex 复用 adapters 的动态发现）
T37 ─> T57（ubo executor 的端口）
T38 ─> T52（provider 基类与 data 链顺序）
T39 ─> T56（内置模板资产）
T40 ─> T61/T64（数据集）
T56/T61/T62 ─> T63（接线）
```

## 2. 新增配置项（T31 写进 `Settings`）

| 字段 | 默认 | 用途 |
|---|---|---|
| `opa_url` | `http://localhost:8181` | OPA 决策接口（T50） |
| `nacos_url` | `http://localhost:8848` | Nacos 配置中心（T58） |
| `nacos_username` / `nacos_password` | `nacos` / `""` | Nacos 认证 |
| `nacos_namespace` | `public` | 配置命名空间 |
| `degrade_poll_interval_s` | `30` | 配置轮询间隔（US-15 AC1 的 30 秒） |
| `vllm_model` | `qwen3-1.7b-4bit` | 本机 vLLM 的模型名（T32） |
| `local_model_required` | `false` | true 时私有资料只允许本地（即便机构开了云端） |
| `akshare_enabled` | `true` | 关闭 AKShare 层（只调试用） |
| `export_max_bytes` | `524288000` | 底稿包 zip 上限（500 MiB） |
| `private_max_upload_bytes` | `104857600` | 单文件上传上限（100 MiB） |
| `upload_max_files` | `20` | 单次上传文件数上限 |
| `ocr_confidence_threshold` | `0.80` | OCR 低置信度阈值（US-03 AC3） |
| `qcc_rate_per_min` | `20` | 企查查每分钟调用上限 |

已存在、直接复用：`vault_url`、`vllm_url`、`mineru_url`、`qcc_api_key`、`qcc_daily_quota`、
`oidc_issuer`、`oidc_jwks_url`、`auth_mode`、`data_key`。

## 3. 实体集合（rules：`service/sets.py`）

在 `services/rules/README.md` 的 9 个集合之外新增（T37 实现，规则集 YAML 已在用）：

| 集合 | 定义 |
|---|---|
| `substantial_shareholders` | `shareholder` 事实中 ratio ≥ `thresholds.substantial_shareholder_ratio`（默认 0.10）的持有人（直接或间接） |
| `connected_persons` | HK-01/HK-02 的人：officers ∪ 过去 `lookback_months` 内离任的董事/监事/最高行政人员 ∪ substantial_shareholders |
| `controlled_companies` | `connected_persons` 经 HOLDS（比例 ≥ `control_ratio`，默认 0.30）或 CONTROLS 可达的公司（≤ 2 跳） |
| `former_officers` | `officer` 事实中 `term_end` 早于今天且距今 ≤ `former_employee_lookback_years` 的人员；`term_end` 缺失但 resume 里有"曾任/离任"的也算 |
| `cornerstone_investors` | `cornerstone_investor` 事实的投资者实体 |
| `underwriters` | `underwriter` 事实的机构实体（保荐人/整体协调人/账簿管理人） |
| `cornerstone_counterparties` | `issuer_side ∪ underwriters`（HKC-01 的目标侧） |
| `contract_counterparties` | `contract_term` 事实的对方实体（PV-06） |
| `visit_subjects` | `visit_record` 事实的受访人/单位实体（PV-07） |
| `ubo_targets` | KYB 项目的被穿透企业（`projects.issuer_entity_id`） |

所有集合都只取 `verify_status ∈ (verified, verified_fuzzy)` 的事实；`org_id` 过滤沿用 M1。

## 4. executor 语义（T37/T57 实现）

新增的 7 个 executor，语义必须与这里一致（`contracts/types/ruleset.schema.json` 只校验参数形状）：

### `connected_party`（hk_14a HK-01～HK-04）
对每个 `target ∈ params.targets`，按 `params.category` 判定是否构成 14A 关连人士：

| category | 判定 |
|---|---|
| `director_or_senior_management_12m` | target 与 issuer 或其子公司之间有 `DIRECTOR_OF`/`SUPERVISOR_OF`/`EXECUTIVE_OF` 边，且任职期间与"过去 `lookback_months` 个月"有交集（`term_start`/`term_end` 缺省视为在任） |
| `substantial_shareholder` | target ∈ `substantial_shareholders`（HOLDS → issuer 的 ratio ≥ `substantial_shareholder_ratio`） |
| `associate_of_connected_person` | target 是某个 connected person 的"联系人"：经 HOLDS（最后一条边 ratio ≥ `control_ratio`）可达 target，或 target 与 connected person 之间有 `FAMILY_OF`（仅有披露的） |
| `connected_subsidiary` | target 是 issuer 的子公司（`subsidiary` 事实或 HOLDS ≥ 0.5），且某 connected person 对 target 的直接或间接表决权合计 ≥ `subsidiary_voting_ratio` |

命中时：`subject` = 该关连人士（substantial_shareholder/联系人的起点），`object` = target；
`detail` 写比例或任职文本；`evidence` 取路径上每条边的 `fact_ids`。

### `disclosure_gap`（HK-05）
取本次运行中 `params.connected_rules`（HK-01～HK-04）已命中的 (subject, object) 对，若该对在
`params.disclosure_kind`（`connected_transaction`）事实里**没有**任何一条覆盖（同一 counterparty 且期间与交易年度相交），
则命中。招股书完全没有"关连交易"章节时按 `treat_missing_disclosure_chapter_as`：`data_insufficient`（默认）
或 `not_disclosed`。命中时 `subject`/`object` 沿用被引用的关连人士规则的那一对。

### `counterparty_condition`（CN-05/06/07）
对每个 `target ∈ params.targets`，按 `params.check`：

| check | 判定（只用 `registry_facts` 与事实，不联网） |
|---|---|
| `deregistered_after_transaction` | target 的 `registry:basic`.status ∈ {deregistered, revoked} 或 `registry:change_record` 里有"注销/股权转让"，且变更日期之后仍有 `related_transaction`/`top_customer`/`top_supplier` 事实（`require_transaction_after_change`）；`lookback_years` 限定变更日期在报告期内 |
| `newly_established` | `registry:basic`.established_on 距该 target 最早一条交易事实的年度 ≤ `established_within_months`，且该年 share ≥ `min_share` |
| `former_employee` | 某 `former_officers` 人员与 target 之间有 HOLDS / DIRECTOR_OF / EXECUTIVE_OF 边（或 target 的 `registry:officer` 里有同名），且离任距今 ≤ `lookback_years`；`subject` = 该前员工，`object` = target |

`registry:basic` 缺失且 target 没有股权/任职数据 → 该 target 计入 `data_insufficient`（不是未命中）。

### `bank_pattern`（cn_private PV-01～05）
只在 `bank_transactions`（未被软删除、`paired_txn_id` 配对的两条都不计入，除非 `exclude_paired_transfers=false`）上做：

| pattern | 判定 |
|---|---|
| `offsetting_flows` | 同一 counterparty（`counterparty_entity_id` 或 `counterparty_acct_hash` 相同）在 `window_days` 个工作日内，既有一笔 `direction=out`（发行人付给对手方）又有一笔 `direction=in`（对手方付给发行人），两笔金额差 ≤ `ratio_threshold`。`evidence` 两条 txn |
| `related_party_funds` | 交易对手 ∈ `target_sets`（默认 `issuer_side`）的任一集合，或对手方名称经实体消解后与关联方同名 → 每对 (对手方, 方向) 汇总一条 |
| `large_unusual` | 单笔或同一对手方同日累计 > `amount_threshold`（默认 100 万），且对手方不在已知 customers/suppliers → 命中；`min_occurrences` 控制最少笔数 |
| `personal_account_settlement` | 账户 `account_type=personal`（或对手方是个人账户）且对手方 ∈ customers/suppliers，单笔 > `personal_account_min_amount` |
| `period_end_spike` | 交易日期在最近一个会计期末前后 `period_end_days` 天内，单笔 > `amount_threshold`，且同一对手方在该窗口的笔数 ≤ `min_occurrences`（低频） |

没有 `bank_transactions` 时输出 `data_insufficient`，`missing_requirements = [bank_transactions]`（不写"未发现"）。

### `terms_deviation`（PV-06）
把 `contract_term` 事实按 `params.group_by`（默认 `subject`，即合同标的）分组；每组内取 `params.field` 的数值
（`unit_price` 取 `unit_price.value`；`credit_days` 取整数；`settlement` 按字符串众数）；
`|x - median| / median > max_deviation` 即命中。样本 < `min_samples`（默认 3）→ 该组 `data_insufficient`。
单位不同（`unit_price.currency`/`unit_text` 不一致）不比较，计入 `data_insufficient`。

### `address_overlap`（PV-07）
取 `visit_record` 的 `params.visit_field`：`address` 与 `entities.attrs.registered_address` 规范化
（NFKC、去空白、去"省/市/区/街道"后缀差异）后相等即命中；`interviewee_name`/`org_name` 与实体名称相等且长度
≥ `min_name_length` 才命中（防"张伟"误报）。`subject` = 重合的实体，`object` = 受访单位。

### `ubo`（KYB-01～03）
1. 调 `GraphPort.compute_ubo(project_id, root, max_hops, treat_cycle_as)` 拿 `[{person, ratio, path, incomplete}]`；
2. `equity_25`：ratio ≥ `params.threshold`（Decimal 比较，≥ 而非 >）；
3. `control_kinds` 非空时，把 `control_arrangement`/`voting_proxy`/`concert_party` 事实里的控制人合并进来
   （`control_type` 取对应枚举），**不要求**持股达阈值；
4. `fallback=senior_management`：以上都没有结果时，把 issuer 的 officers 里职位 ∈ {chairman, ceo, cfo, director}
   的人作为 `senior_management_fallback` 输出（证件信息"待客户提供"）；
5. 同一自然人按 `person_entity_id` 求和（不是按姓名）；环形持股由 graph 侧截断，这里只透传 `cycles_truncated`。

## 5. 每个任务的文件、接口、算法与测试

> 格式：**Files** / **Interfaces**（consumes/produces 的精确签名）/ **Algorithm**（一句话）/ **Tests**。

### T31 M2–M4 数据模型、配置与错误码
**Files** `nexus_common/{models,errors,config}.py`、`nexus_contracts/constants.py`；`tests/unit/test_m2m4_models.py`、`test_m2m4_settings_errors.py`、`tests/integration/test_m2m4_rls.py`
**Interfaces** produces：`
`Base.metadata` 中新增 13 个 `Mapped` 类（类名 = 表名驼峰：`OrgSsoConfig`、`ModelVersion`、`ModelRoute`、`DegradeEvent`、`FaultInjection`、`ConfigChange`、`ProviderQuotaDay`、`ExportItem`、`UploadBatch`、`OcrRun`、`UboResult`、`EvalDataset`、`FinetuneRun`）；
`ErrorCode` +18 值；`Settings` +13 字段（见 §2）；`TASK_NAMES` +5 条（与 `contracts/tasks.yaml` 的 name → queue 一致）、
`BREAKER_NAMES` +`opa`/`nacos`/`akshare`/`gleif`。consumes：`db/migrations/0002_m2m4.up.sql`、`planning/data-model-m2m4.md`、`contracts/tasks.yaml`。
**Algorithm** 迁移是唯一事实来源，ORM 逐列照抄（含 `server_default`、`CheckConstraint`、部分唯一索引的 `postgresql_where="is_deleted = 0"`）；
常量表与契约逐项对齐（否则 `run_step` / `breaker()` 会 KeyError）。
**Tests** `test_m2m4_models.py::test_metadata_tables_match_migration`、`::test_partial_unique_indexes_literal_predicates`、`::test_fact_kind_check_values`；`test_m2m4_settings_errors.py::test_new_settings_defaults`、`::test_error_codes_match_contract`、`::test_task_names_match_contract`、`::test_breaker_names`；`test_m2m4_rls.py::test_new_tables_are_org_isolated`（integration）。

### T32 Keycloak OIDC 与本地 vLLM 路由
**Files** `nexus_common/auth.py`、`nexus_common/llm/`、`native/vllm/`；`tests/unit/test_auth_oidc.py`、`test_llm_local_route.py`
**Interfaces** produces：`verify_oidc_token(token: str) -> dict`、`principal() -> Principal`（FastAPI 依赖，签名不变）、
`encode_principal_header(principal, exp_seconds=60) -> str`；`complete_json(purpose: str, messages: list[dict], schema: dict, *, data_class: Literal["public","private"], org_id: UUID) -> dict`（签名不变，私有路径改路由）。
consumes：`nexus_common/resilience.breaker("vllm")`、`settings.vllm_url/vllm_model`、`llm/routes.yaml`。
**Algorithm** OIDC = JWKS 缓存 + RS256 验签 + `iss/aud/exp` 三元校验；private 路由只查 `data_class: private` 的 vllm 条目，连不上就抛 `LOCAL_MODEL_UNAVAILABLE`。
**Tests** `test_auth_oidc.py::test_valid_token_principal`、`::test_aud_mismatch_unauthorized`、`::test_expired_token_code`、`::test_jwks_cache_survives_fetch_error`；`test_llm_local_route.py::test_private_never_falls_back_to_deepseek`、`::test_private_allowed_by_org_but_local_preferred`、`::test_vllm_500_is_transient`。

### T33 compose auth / ops profile
**Files** `deploy/compose/{docker-compose.yml,keycloak/,nacos/,prometheus/,grafana/,env/}`
**Interfaces** produces：compose profiles `auth`（keycloak、opa）、`ops`（+nacos、prometheus、grafana）、core 增加 `vault` + `vault-worker`；Grafana 看板 `nexus-health.json`、告警 `alerts.yml`。consumes：各服务的 `/metrics`（`nexus_*` 指标名）。
**Algorithm** profile 隔离 + 内存上限合计 ≤ 13GB；所有密码走 `.env` 插值，缺变量立即失败。
**Tests** `deploy/compose/tests/test_compose_profiles.py::test_profiles_isolated`、`::test_mem_budget`、`::test_no_hardcoded_secrets`、`::test_vault_in_core`。

### T34 K8s + Kuboard
**Files** `deploy/k8s/`、`deploy/kuboard/`
**Interfaces** produces：`kustomize build deploy/k8s/overlays/local` 可渲染的 base/overlays；Kuboard 安装与导入步骤。consumes：`deploy/compose/docker-compose.yml` 的服务与内存预算。
**Algorithm** Kustomize base（基础设施 + 9 服务 + vault + migrate Job）+ overlay `auth`（keycloak/opa）；`pull_policy: Never`。
**Tests** `deploy/k8s/tests/test_kustomize_build.py::test_render_ok`、`::test_auth_overlay_adds_keycloak_opa`、`::test_no_secrets_committed`。

### T35 合成数据生成器
**Files** `scripts/synthetic/`、`services/vault/tests/fixtures/synthetic/`
**Interfaces** produces：`generate(out_dir: Path, seed: int, patterns_per_type: int = 2) -> SyntheticManifest`；
`SyntheticManifest {files: [{path, sha256, doc_type, planted: [rule_id], positive: bool, note}], seed}`。consumes：`openpyxl`、`python-docx`、`reportlab`（如已在锁文件；否则用 docx/pdf 最小实现）。
**Algorithm** 固定 seed 的伪随机 + 模板化文本；每种植入模式按"正样本满足阈值、负样本差一点"生成。
**Tests** `scripts/synthetic/tests/test_generate.py::test_reproducible`、`::test_patterns_match_rules`、`::test_marked_synthetic`、`::test_balance_break_rows`。

### T36 北交所采集器
**Files** `services/ingest/src/nexus_ingest/adapters/{__init__,bse}.py`；`tests/unit/test_adapters_bse.py`
**Interfaces** produces：`class BseCollector:` 实现 `Collector`（`search/get_issuer/list_files/download`，签名见 `adapters/base.py`）；`COLLECTOR = BseCollector`；`get_collector(exchange: str) -> Collector`（动态 import `adapters.<exchange>`）。
consumes：`tests/fixtures/bse/real_*.json`、`nexus_common.http.client("bse")`、`nexus_common.resilience.breaker("bse")`。
**Algorithm** POST form + 三个必需头 → 剥 `null(...)` → Jackson 日期用 `.time` 毫秒；doc_type 按标题关键词 + 键名双重判定。
**Tests** `test_adapters_bse.py::test_search_from_recorded_response`、`::test_list_files_classifies_prospectus_and_inquiry`、`::test_403_html_raises_transient`、`::test_required_headers_sent`、`::test_item_no_lookup`。

### T37 规则执行器扩展 + cn_ipo 1.1.0
**Files** `services/rules/src/nexus_rules/service/{sets,executors}.py`、`contracts/rulesets/cn_ipo.yaml`；`tests/unit/test_sets_m2m4.py`、`test_executors_m2m4.py`；
另外同步 `services/rules/tests/{unit/test_loader.py,integration/test_runs_api.py}` 与
`services/gateway/tests/integration/test_review_api.py` 里硬编码的 1.0.0 / 8 条规则
**Interfaces** produces：`build_sets(facts: FactsPort, graph: GraphPort, thresholds) -> EntitySets`（新增 10 个集合，见 §3）；
`class Executor(Protocol): def run(self, rule: Rule, ctx: ExecContext) -> RuleOutcome`，注册表 `EXECUTORS: dict[str, Executor]` 增加
`connected_party`、`disclosure_gap`、`counterparty_condition`、`bank_pattern`、`terms_deviation`、`address_overlap`、`ubo`。
consumes：`GraphPort.find_paths/neighbors/compute_ubo`、`FactsPort.facts(kind)/registry_facts(kind)/bank_transactions()`（新增第 3 个方法，返回 `list[BankTxnView]`）。
**Algorithm** 见 §4；全部纯函数、Decimal、按 (subject, object) 去重、coverage.layers 按 provider 计数。
**Tests** `test_sets_m2m4.py::test_substantial_shareholders_threshold`、`::test_connected_persons_include_former_within_12m`、`::test_former_officers`；`test_executors_m2m4.py::test_hk_01..05`、`::test_cn_05_deregistered_with_later_transaction`、`::test_cn_06_newly_established`、`::test_cn_07_former_employee`、`::test_pv_01..07`、`::test_kyb_01..03`、`::test_cycle_truncated`、`::test_no_bank_data_is_insufficient`。

### T38 registry GLEIF 层
**Files** `services/registry/src/nexus_registry/providers/gleif.py`；`tests/unit/test_provider_gleif.py`
**Interfaces** produces：`class GleifProvider(Provider)`：`name = "gleif"`、`available() -> bool`、`lookup(entity: EntityView, fact_kinds: set[str]) -> ProviderResult(facts: list[RegistryFactDraft], skipped: list[Skip])`。consumes：`tests/fixtures/gleif/real_*.json`、`nexus_common.http.client("gleif")`。
**Algorithm** LEI → `/lei-records/{lei}`（basic）+ `/direct-parent` + `/ultimate-parent`（parent）；404 `Related resource not found` = 没有母公司数据。
**Tests** `test_provider_gleif.py::test_basic_and_parents`、`::test_no_parent_is_not_applicable`、`::test_name_must_match_exactly`、`::test_invalid_lei_skipped`、`::test_self_parent_ignored`。

### T39 内置底稿模板资产
**Files** `services/agent/src/nexus_agent/templates/{sac_ipo,cicpa_1323,kyb_ubo,generic_dd}/`（`template.docx` + `mapping.yaml` + `build.py`）；`tests/unit/test_template_assets.py`
**Interfaces** produces：`TEMPLATES: dict[str, TemplateAsset]`，`TemplateAsset {code, kind, docx_path, mapping_path, placeholders: set[str], items: list[TemplateItem]}`；
`TemplateItem {code, title, source: Literal["rule","fact_query","graph","manual"], when_missing: Literal["manual_required","not_applicable"], sort_order}`。consumes：`docxtpl`/`python-docx`。
**Algorithm** 占位符命名 `{{ item.<code>.<field> }}`；mapping.yaml 的 items 是渲染器的唯一输入。
**Tests** `test_template_assets.py::test_placeholders_match_mapping`、`::test_sac_ipo_covers_required_codes`、`::test_kyb_template_marks_missing_id`、`::test_every_item_declares_when_missing`。

### T40 评测数据集
**Files** `eval/datasets/<suite>/<version>/{cases.jsonl,meta.json}`；`eval/tests/test_datasets.py`
**Interfaces** produces：`EvalCase {case_key, input, expected, negative: bool, tags: list[str]}`；`DatasetMeta {suite, version, case_count, status: Literal["ready","pending"], company_scope: list[str], source, license, note}`。consumes：spec §21 的指标定义。
**Algorithm** 每行一个 JSON；`status=pending` 的数据集不参与指标；company_scope 决定训练/评测划分。
**Tests** `eval/tests/test_datasets.py::test_cases_schema`、`::test_case_keys_unique`、`::test_positive_and_negative_present`、`::test_company_scope_disjoint`、`::test_meta_present`、`::test_no_personal_data`。

### T41 前端 底稿包页面
**Files** `web/src/pages/exports/{index.tsx,exports.test.tsx,exports.msw.ts}`
**Interfaces** consumes `useExports(projectId)` → `GET /projects/{id}/exports`、`useApproveExport()` → `POST .../exports/{id}:approve`、`GET .../manifest`；`<ProblemAlert>`/`<DegradeBadge>`/`useMe()`。
produces `ExportsPage`（列表 + 详情 + 批准表单）。
**Algorithm** 目录项按 `sort_order` 渲染，`manual_required`/`not_applicable` 必须显示原因；批准按钮只对名单内 reviewer 可见。
**Tests** `exports.test.tsx::test_list_and_status`、`::test_approve_flow`、`::test_manual_required_reason`、`::test_manifest_409_problem_alert`。

### T42 前端 机构自定义模板页面
**Files** `web/src/pages/templates/{index.tsx,templates.test.tsx,templates.msw.ts}`
**Interfaces** consumes `GET/POST /templates`、`DELETE /templates/{id}`；multipart 上传；422 `TEMPLATE_INVALID` 的 `errors[]`。
produces `TemplatesPage`。
**Algorithm** 逐项显示 placeholder + message；内置模板禁删；>20MiB 前端先拦。
**Tests** `templates.test.tsx::test_builtin_cannot_delete`、`::test_invalid_placeholder_errors`、`::test_upload_adds_version`、`::test_oversize_blocked`。

### T43 前端 私有资料上传页面
**Files** `web/src/pages/uploads/{index.tsx,uploads.test.tsx,uploads.msw.ts}`
**Interfaces** consumes `GET/POST /projects/{id}/uploads`（multipart）、`GET /uploads/{batch_id}`。
produces `UploadsPage`。
**Algorithm** 前端先做类型/数量/大小校验；合成数据徽标必须可见；批次状态轮询到 imported。
**Tests** `uploads.test.tsx::test_upload_batch_progress`、`::test_reject_unsupported_type`、`::test_synthetic_badge`、`::test_too_large_keeps_selection`。

### T44 前端 银行流水页面
**Files** `web/src/pages/bank/{index.tsx,bank.test.tsx,bank.msw.ts}`
**Interfaces** consumes `GET /projects/{id}/bank/imports`、`POST .../{import_id}:confirm`、`GET /bank/transactions`。
produces `BankPage`（导入列表 + 映射确认表单 + 明细表）。
**Algorithm** 映射表单缺必填列时禁用提交；`balance_ok=false` 的行高亮不隐藏；账号只显示后四位。
**Tests** `bank.test.tsx::test_proposed_mapping_prefilled`、`::test_confirm_shows_counts`、`::test_balance_break_highlighted`、`::test_account_masked`。

### T45 前端 案件内问答页面
**Files** `web/src/pages/qa/{index.tsx,qa.test.tsx,qa.msw.ts}`
**Interfaces** consumes `GET/POST /qa/sessions`、`GET/POST .../messages`；引用点击跳 `/projects/:id/documents/:doc/page/:page`。
produces `QaPage`。
**Algorithm** 逐句引用角标；`dropped_sentences` 提示；"未找到依据"用中性样式；L1 显示 `DegradeBadge`。
**Tests** `qa.test.tsx::test_answer_with_citations`、`::test_dropped_sentences_notice`、`::test_no_evidence_neutral`、`::test_l1_badge`。

### T46 前端 KYB 页面
**Files** `web/src/pages/kyb/{index.tsx,kyb.test.tsx,kyb.msw.ts}`
**Interfaces** consumes `POST /kyb/projects`、`GET/POST /kyb/projects/{id}/ubo`。
produces `KybPage`。
**Algorithm** 按比例倒序；`incomplete`/`cycles_truncated` 顶部提示；兜底高管标"待客户提供"。
**Tests** `kyb.test.tsx::test_owner_table_sorted`、`::test_incomplete_banner`、`::test_fallback_flagged`、`::test_invalid_uscc_blocked`。

### T47 前端 评测面板
**Files** `web/src/pages/eval/{index.tsx,eval.test.tsx,eval.msw.ts}`
**Interfaces** consumes `GET /eval/summary`、`GET /eval/runs`、`GET /eval/runs/{id}`、`POST /eval/runs`。
produces `EvalPage`。
**Algorithm** SC 卡片 + 趋势 + 逐例表；`null` 指标显示 `—`；同 suite running 时禁用触发。
**Tests** `eval.test.tsx::test_sc_cards_and_trend`、`::test_failed_cases_filter`、`::test_start_run_202`、`::test_eval_running_conflict`。

### T48 前端 机构设置页面
**Files** `web/src/pages/settings/{index.tsx,settings.test.tsx,settings.msw.ts}`
**Interfaces** consumes `GET/PATCH /org/settings`、`GET /org/audit-logs`；`useMe()` 判角色。
produces `SettingsPage`。
**Algorithm** 变更理由必填；云端模型开关二次确认；审计日志只读。
**Tests** `settings.test.tsx::test_toggle_requires_reason_and_audits`、`::test_analyst_forbidden`、`::test_invalid_threshold_json`、`::test_audit_filter_denied`。

### T49 前端 系统健康页面
**Files** `web/src/pages/system/{index.tsx,system.test.tsx,system.msw.ts}`
**Interfaces** consumes `GET/PUT /system/degrade`、`GET /system/models`、`GET/PUT /system/model-routes`、`POST /system/fault-injections`。
produces `SystemPage`。
**Algorithm** L0–L4 与熔断器状态配色；额度 < 20% 标红；private 路由禁选云端模型；故障注入只 platform_admin。
**Tests** `system.test.tsx::test_degrade_level_and_events`、`::test_set_level_with_reason`、`::test_quota_warning`、`::test_private_route_cloud_disabled`。

### T50 OPA ABAC
**Files** `deploy/opa/{policy.rego,data.json,policy_test.rego}`、`services/gateway/src/nexus_gateway/authz.py`、gateway 测试
**Interfaces** produces：`authorize(principal: Principal, action: Action, project: Project) -> None`（无权限抛 `NexusError`，签名不变）；
OPA 输入 `{user: {org_id, roles, project_groups}, project: {org_id, group_id, confidentiality, reviewer_ids, analyst_ids, created_by}, action}`，
输出 `{allow: bool, reason: str}`；`Action = Literal["read","write","review","export_approve","manage_members","manage_project"]`。
consumes：`settings.opa_url`、`nexus_common.resilience.breaker("opa")`。
**Algorithm** P1–P5 逐条 Rego 规则；gateway 只做输入构造 + 决策解释；OPA 不可用 fail closed。
**Tests** `test_authz_opa.py::test_p1..p5_allow_deny`、`::test_opa_unavailable_fail_closed`、`::test_off_mode_uses_local_rules`；`test_abac_p1_p5.py::test_cross_org_zero_rows`、`::test_restricted_requires_reviewer_list`、`::test_export_requires_four_eyes`。

### T51 graph 跨公司穿透 / 实体搜索 / UBO
**Files** `services/graph/src/nexus_graph/{app.py,routers/entities.py,service/{cross_issuer,entity_search,ubo_graph}.py}`；3 个测试文件
**Interfaces** produces：`find_issuers(q: CrossIssuerQuery) -> CrossIssuerResult`；`search_entities(q: str, kind: str | None, limit: int) -> list[EntityRef]`；
`compute_ubo(q: UboQuery) -> UboGraphResult`；HTTP：`POST /internal/graph/cross-issuers`、`GET /internal/graph/entities/search`、`POST /internal/graph/projects/{project_id}/ubo`（契约 operationId）。
consumes：`GraphStore`（Neo4j / pg_snapshot 两种实现，M1 已有）、`entities/entity_aliases/projects` repo。
**Algorithm** k 跳 BFS（双向边、按最短路径去重）；UBO = 反向沿 HOLDS 的 DFS，比例相乘、访问集合检测环。
**Tests** `test_cross_issuer.py::test_shortest_paths_within_hops`、`::test_other_org_private_edges_excluded`、`::test_soft_deleted_projects_excluded`、`::test_pg_snapshot_truncates_to_two_hops`；`test_entity_search.py::test_uscc_exact_before_fuzzy`、`::test_same_name_not_merged`；`test_ubo_graph.py::test_ratio_product_and_sum`、`::test_cycle_truncated`、`::test_missing_layer_incomplete`。

### T52 registry 企查查 / AKShare / 额度
**Files** `providers/{qcc,akshare,quota}.py`、`routers/{search,quota}.py`、`app.py`；3 个测试文件
**Interfaces** produces：`class QccProvider(Provider)`（无 key → `available()=False`）、`class AkshareProvider(Provider)`、
`class QuotaLedger:` `reserve(provider: str, org_id: UUID | None) -> ReserveResult(ok: bool, remaining: int, reset_at: datetime)`、
`report(org_id) -> list[ProviderQuota]`；HTTP：`POST /internal/registry/search`、`GET /internal/registry/quota`。
consumes：`settings.qcc_api_key/qcc_daily_quota/qcc_rate_per_min`、`registry_facts` 缓存、`tests/fixtures/akshare/real_*.json`。
**Algorithm** 缓存（30 天）→ qcc（Redis 日额度 + 每分钟令牌桶）→ akshare（公开接口）→ gleif；额度耗尽即跳过并 `degrade.note(2, "qcc_mcp")`。
**Tests** `test_provider_qcc.py::test_no_key_is_skipped_disabled`、`::test_quota_exhausted_degrades`、`::test_cache_hit_skips_paid`、`::test_401_is_error_not_crash`；`test_provider_akshare.py::test_top10_holders_ratio_divided`、`::test_non_listed_not_applicable`、`::test_success_false_error`；`test_quota.py::test_daily_ledger_upsert`、`::test_reset_at`、`::test_redis_down_fallback`。

### T53 vault 服务
**Files** `services/vault/`（app.py、routers/{uploads,bank}.py、service/{uploads,bank,mappings}.py、repo/、tasks.py、mappings/*.yaml）
**Interfaces** produces：`create_upload_batch(req: UploadBatchRequest) -> UploadBatchResult`；
`propose_bank_import(req: BankImportRequest) -> BankImportResult`；`confirm_bank_import(import_id: UUID, req: BankImportConfirmRequest) -> BankImportResult`；
`standardize(rows: list[dict], mapping: BankColumnMapping) -> list[TxnDraft]`；`check_balance_continuity(txns: list[TxnDraft]) -> int`；
`pair_internal_transfers(txns) -> int`。Celery：`vault.import_document`、`vault.purge_expired`。
consumes：`nexus_common.{crypto,storage}`、`bank_statement_mappings`、`complete_json(purpose="map_columns")`。
**Algorithm** 列映射 → 逐行规范化（Decimal、日期多格式）→ 余额连续性 → 配对 → 单事务批量插入。
**Tests** `test_bank_standardize.py::test_known_bank_mapping`、`::test_unknown_format_proposed`、`::test_date_formats`、`::test_balance_break_flagged`、`::test_pairing_dedupes`；`test_upload_batch.py::test_retention_until`、`::test_private_bucket_key`；`test_bank_import.py::test_confirm_is_atomic`、`::test_account_encrypted`（integration）。

### T54 extract-worker 私有资料抽取
**Files** `services/extract_worker/src/nexus_extract_worker/{tasks,tasks_private}.py`、`repo/private.py`、`prompts/private/`；`tests/unit/test_extract_private.py`
**Interfaces** produces：`extract_private_document(document_id: UUID, doc_type: str) -> dict`（Celery 任务 `extract.extract_private_document`，返回字段见契约）；
`KIND_BY_DOC_TYPE = {"contract": "contract_term", "visit_record": "visit_record", "confirmation": "confirmation"}`。
consumes：T11 的 `verify_quote`、`merge_facts`、`plan_extraction_chunks`；`complete_json(purpose="extract")`。
**Algorithm** 章节路由 → 切片 → LLM（只本地）→ 合并 → 逐字/fuzzy 校验 → 写 facts + extraction_runs。
**Tests** `test_extract_private.py::test_contract_fields`、`::test_visit_scanned_fuzzy`、`::test_confirmation_reply_status`、`::test_local_unavailable_no_cloud`、`::test_empty_result_succeeds`。

### T55 parse-worker OCR 链
**Files** `services/parse_worker/src/nexus_parse_worker/{tasks.py,service/ocr.py,repo/ocr.py}`；`tests/unit/test_ocr.py`、`test_ocr_chain_fallback.py`
**Interfaces** produces：`ocr_page(image: bytes, page_no: int) -> OcrResult(text, tables, engine, confidence, attempts)`；
`should_ocr(page: ParsedPage) -> bool`；`write_ocr_runs(document_id, results)`。consumes：`settings.mineru_url/ocr_confidence_threshold`、`breaker("mineru")`、Docling/EasyOCR。
**Algorithm** 无文本层且含图像 → MinerU OCR → Docling+EasyOCR → needs_manual；置信度与表格列数一致性决定 status。
**Tests** `test_ocr.py::test_ocr_page_marks_engine_and_confidence`、`::test_low_confidence_threshold`、`::test_table_structure_mismatch`、`::test_text_layer_not_ocr`；`test_ocr_chain_fallback.py::test_mineru_down_uses_easyocr`、`::test_all_fail_needs_manual`、`::test_idempotent_reparse`。

### T56 agent 底稿包与模板校验
**Files** `services/agent/src/nexus_agent/{service/{exports,manifest,templates}.py,routers/{exports,templates}.py,prompts/draft/}`；2 个测试
**Interfaces** produces：`build_export(project: Project, export: Export, template: TemplateAsset) -> BuildResult(item_counts, manifest_sha256, dropped_sentences)`；
`verify_manifest(zip_bytes: bytes, manifest: dict) -> list[str]`；`validate_template(req: TemplateValidateRequest) -> TemplateValidateResult`；
`render_docx(template: TemplateAsset, context: dict) -> bytes`。consumes：T39 的模板资产、`complete_json(purpose="draft")`、`storage.put_object("exports-<org>", ...)`。
**Algorithm** 逐目录项 → 程序生成表格/图 + LLM 叙述 → 逐句引用复验 → 写 export_items → 打 zip → manifest。
**Tests** `test_exports.py::test_all_5_12_items_present`、`::test_manual_required_has_reason`、`::test_manifest_verify_detects_tamper`、`::test_unverified_sentence_dropped`、`::test_no_flags_writes_not_found_text`、`::test_private_draft_never_cloud`；`test_templates.py::test_unmapped_placeholder_errors`、`::test_version_increments`。

### T57 rules KYB UBO
**Files** `services/rules/src/nexus_rules/{app.py,routers/ubo.py,service/ubo_engine.py}`；`tests/unit/test_ubo_engine.py`、`tests/integration/test_ubo_api.py`
**Interfaces** produces：`compute_ubo(project_id: UUID, entity_id: UUID | None, rule_ids: list[str], persist: bool = True) -> UboRunResult`；
HTTP `POST /internal/rules/ubo`（契约 operationId `rulesComputeUbo`）。consumes：`GraphPort.compute_ubo`、`kyb_ubo` 规则集、`ubo_results`。
**Algorithm** 见 §4 的 `ubo`；持久化按 (project, entity, person, control_type) upsert。
**Tests** `test_ubo_engine.py::test_equity_25_aggregates_paths`、`::test_control_arrangement_without_25pct`、`::test_fallback_senior_management`、`::test_cycle_approximate`、`::test_threshold_is_inclusive`；`test_ubo_api.py::test_persists_and_upserts`、`::test_non_kyb_project_422`。

### T58 Nacos / 降级 / 熔断 / 限流 / 故障注入 / 指标
**Files** `nexus_common/{nacos,degrade}.py`、`nexus_common/observability/metrics.py`、`scripts/fault_injection.py`；3 个测试
**Interfaces** produces：`class NacosClient:` `get(key: str, default: Any) -> Any`、`subscribe(keys: list[str])`、`last_change(key) -> ConfigChange | None`；
`current_level(org_id: UUID | None) -> int`（签名不变，语义扩展）；`note(level: int, component: str, reason: str, trigger: str = "auto") -> None`；
`script.assert_component(name: str) -> None`（注入检查，供 client/provider 调用）；指标 `nexus_provider_quota_remaining`、`nexus_celery_queue_depth`。
consumes：`config_changes`、`degrade_events`、`fault_injections`、`breaker` 配置。
**Algorithm** 长轮询 30s + 本地 TTL 缓存；降级等级 = max(全部来源)；注入按 `active_until` 过期。
**Tests** `test_nacos.py::test_hot_reload_within_30s`、`::test_unavailable_falls_back`、`::test_change_recorded`；`test_degrade_levels.py::test_max_of_sources`、`::test_l4_does_not_block_reads`、`::test_breaker_thresholds_from_config`；`test_fault_injection.py::test_off_component_transient`、`::test_expired_injection_ignored`、`::test_slow_mode_delays`。

### T59 gateway M2–M4 路由
**Files** `services/gateway/src/nexus_gateway/{app.py,middleware.py,routers/{exports,templates,uploads,bank,qa,kyb,entities,org,system,eval}.py}`；2 个测试
**Interfaces** produces：10 个 router（operationId 逐字照契约）；`RateLimitMiddleware` / `rate_limited()`（机构/用户/路由三维度）。
consumes：`load_project`/`load_in_project`（T13）、`authorize`（T50）、内部服务（vault/agent/rules/graph）、repository（只读）。
**Algorithm** router 只做参数解析 + 归属 + 角色 + 转发；写操作走所属服务；上传在 gateway 校验后直接写 MinIO 再调 vault。
**Tests** `test_m2m4_routes.py::test_every_contract_operation_id_mounted`、`::test_cross_org_404`、`::test_upload_too_large_413`、`::test_rate_limited_per_org`、`::test_approve_requires_reviewer`；`test_ops_api.py::test_org_settings_audit`、`::test_degrade_and_eval_admin_only`。

### T60 港股采集器
**Files** `services/ingest/src/nexus_ingest/adapters/hkex.py`；`tests/unit/test_adapters_hkex.py`
**Interfaces** produces：`class HkexCollector:`（`Collector` 协议）+ `COLLECTOR`；`resolve_stock_id(code: str) -> int | None`。
consumes：`tests/fixtures/hkex/real_*.json`、`nexus_common.http.client("hkex")`、`breaker("hkex")`。
**Algorithm** 全量 JSON 拉一次 + 本地过滤分页；`ls[]` 逐条映射 doc_type；JSONP 剥外衣。
**Tests** `test_adapters_hkex.py::test_search_filters_locally`、`::test_list_files_from_ls`、`::test_resolve_stock_id_exact_code`、`::test_empty_title_search_is_not_applicable`、`::test_missing_u1_skipped`。

### T61 评测执行器
**Files** `eval/harness/`、`eval/scripts/`、`services/agent/src/nexus_agent/eval_runner.py`；`eval/tests/test_harness.py`
**Interfaces** produces：`run_suite(suite: str, dataset_version: str, config: dict) -> EvalRunResult`；
每个 suite 一个 `Runner`：`run(cases: list[EvalCase], ports: EvalPorts) -> SuiteMetrics`；
`EvalPorts {extract, resolve, rules, qa, ocr, fault_inject}`（测试注入 fake）。
consumes：`eval/datasets/`、`eval_runs/eval_cases`。
**Algorithm** 加载数据集 → 逐例执行 → 指标（P/R/F1、accuracy、完成率）→ 写 cases（expected/actual/passed）。
**Tests** `test_harness.py::test_e2_confusion_matrix`、`::test_pending_dataset_skipped`、`::test_zero_denominator_is_null`、`::test_e7_degrade_labels`、`::test_e10_ocr_rates`。

### T62 案件内问答
**Files** `services/agent/src/nexus_agent/{service/qa.py,routers/qa.py,prompts/qa/}`；`tests/unit/test_qa.py`
**Interfaces** produces：`answer(project: Project, session: QaSession, question: str, history_limit: int = 6) -> QaResult`；
`rewrite_query(question, history) -> str`；`link_entities(query, aliases) -> list[UUID]`；`hybrid_search(project_id, query, limit) -> list[ChunkHit]`；
`rrf_fuse(bm25: list[Hit], dense: list[Hit], k: int = 60) -> list[Hit]`。consumes：`chunks`（BM25 + pgvector）、`model_server`（embed/rerank，熔断降级 L1）、`complete_json(purpose="qa")`、Redis（会话记忆）、`qa_messages`。
**Algorithm** 改写 → 主体识别 → 事实型/描述型路由 → 混合检索 → RRF → rerank → 生成 → 逐句引用校验。
**Tests** `test_qa.py::test_answer_has_verified_citations`、`::test_unverified_sentence_dropped`、`::test_no_evidence_message`、`::test_reranker_down_l1`、`::test_coreference_rewrite`、`::test_private_requires_local_model`。

### T63 agent 接线
**Files** `services/agent/src/nexus_agent/{app.py,tasks.py}`；`tests/unit/test_wiring_m2m4.py`
**Interfaces** produces：app 注册 exports/templates/qa/eval 四个 router；`tasks.py` 注册 `agent.draft_export`、`eval.run_suite`（任务体内延迟 import `nexus_agent.eval_runner`）。consumes：T56/T61/T62 的模块。
**Algorithm** 只做注册与参数解包，不含业务。
**Tests** `test_wiring_m2m4.py::test_routes_mounted`、`::test_tasks_registered`、`::test_m1_tasks_unchanged`。

### T64 微调与模型对比
**Files** `finetune/`（`export_dataset.py`、`train_lora.py`、`evaluate_adapter.py`、`register_model.py`、`configs/default.yaml`、`README.md`、`tests/`）
**Interfaces** produces：`export_dataset(db_url, out_dir, company_split) -> DatasetStats`；`train(config: dict) -> AdapterInfo`；
`evaluate(adapter: AdapterInfo, dataset_version: str) -> EvalRunResult`；`register(adapter, api_base) -> ModelVersion`。consumes：MLX（用户手动安装）、`eval/datasets/`、`POST /system/models`。
**Algorithm** 按公司切分 → QLoRA → 评测 → 注册；没装 mlx 时明确报错并给降级路径。
**Tests** `finetune/tests/test_export_dataset.py::test_only_verified_facts`、`::test_company_split_disjoint`、`::test_small_dataset_warns`、`::test_adapter_dir_no_overwrite`。

### T65 同步 nexus_contracts.constants（planner_delegate）
**Files** `contracts/python/src/nexus_contracts/constants.py`；`packages/nexus-common/tests/unit/test_contracts_constants.py`
**Interfaces** produces：`TASK_NAMES` +5 条（`vault.import_document`/`vault.purge_expired` → vault、
`extract.extract_private_document` → extract、`agent.draft_export`/`eval.run_suite` → agent_control）；
`BREAKER_NAMES` +`opa`/`nacos`/`akshare`/`gleif`。consumes：`contracts/tasks.yaml`。
**Algorithm** 逐项与契约对齐（name → queue 双向一致；队列名必须在 `QUEUES` 里），否则 Celery 会静默丢消息 /
`breaker()` 抛 ValueError。`contracts/` 是受保护路径，所以这个任务标 `planner_delegate: true`。
**Tests** `test_contracts_constants.py::test_task_names_match_contract`、`::test_task_names_queues_known`、`::test_breaker_names`、`::test_task_keys_render`。

### T66 港股招股书事实抽取（underwriter / connected_transaction）
**Files** `services/extract_worker/src/nexus_extract_worker/prompts/hk/`、`service/hk_extract.py`；`tests/unit/test_hk_extract.py`
**Interfaces** produces：`plan_hk_chunks(sections: list[SectionNode], pages: dict[int, str], tables: list[TableRow], kind: str) -> list[ExtractChunk]`；
`KIND_BY_SECTION: dict[str, str]`（`cornerstone`→`cornerstone_investor`、`connected_transactions`→`connected_transaction`、
承销团章节→`underwriter`）；`extract_hk_facts(document_id: UUID) -> ExtractStats`。consumes：T11 的 `merge_facts`/`verify_quote`、
`complete_json(purpose="extract")`、`sections.kind`（M1 已含 `cornerstone`/`connected_transactions`）。
**Algorithm** 章节 kind + 标题关键词（繁体/简体）路由 → 切片 → 抽取 → 合并 → 引用校验；同一机构多角色合并为一条 `underwriter`。
**Tests** `test_hk_extract.py::test_connected_transactions_three_rows`、`::test_cornerstone_investors`、`::test_underwriter_roles_merged`、
`::test_unverified_quote_excluded`、`::test_traditional_and_simplified_headings`、`::test_no_connected_chapter_yields_nothing`。

### T67 事实类型 FactKind 契约扩展（planner_delegate，T30 的第二阶段）
**Files** `contracts/openapi.yaml`、`contracts/ts/api.d.ts`、`contracts/python/src/nexus_contracts/generated/`、
`contracts/tests/test_m2m4_contracts.py`、`web/src/pages/facts/index.tsx`、`web/src/pages/graph/elements.ts`
**Interfaces** produces：`FactKind` 18 值（+`confirmation`/`connected_transaction`/`control_arrangement`/`underwriter`）；
两张 `FACT_KIND_LABELS: Record<Schemas["FactKind"], string>` 各 +4 条中文标签；`STAGED_FACT_KINDS` 清空。
consumes：`contracts/types/facts.schema.json`（T30 已定的 payload）、`contracts/types/llm/extraction.schema.json`。
**Algorithm** 一处改 openapi → `make contracts` → 两个标签表补齐 → 清空分阶段表；三者必须原子地一起改，否则 `tsc` 或契约测试失败。
**Tests** `contracts/tests/test_m2m4_contracts.py::test_new_fact_kinds_declared_everywhere`、`::test_staged_fact_kinds_have_an_owner_task`、
`::test_openapi_fact_kind_matches_web_labels`；前端 `npx tsc -b --noEmit`。

## 6. 契约点（worker 不能改，只能照做）

- 路由路径、operationId、字段名、错误码只用 `contracts/`；新增字段先改契约再说（T30 已定稿）。
- `flags.rule_id` 只允许 `^[A-Z]{2,4}-\d{2}$`；`dedupe_key = <rule_id>:<subject>:<object>`，data_insufficient 用 `-:-`。
- 金额/比例：JSON 十进制字符串，Python `Decimal`，禁止 float；时间一律带时区 UTC。
- 内部服务校验 `project.org_id == principal.org_id`；子资源不属于项目一律 `*_NOT_FOUND`。
- 私有资料：`data_class` 由 `complete_json` 推导，调用方不得声明；私有对象只在 `private-<org_id>` 桶；日志不记原文。

## 7. 测试总则（M2–M4 新增部分）

- 需要容器的测试标 `@pytest.mark.integration`，只用 `nexus_common.testing.fixtures` 的共享 fixture；开发中不许起容器。
- LLM 一律 `FakeLLM`；外部 HTTP 一律 `respx` + 录制的 fixture；CI 不联网。
- 前端每页 `*.test.tsx` + `*.msw.ts`，不依赖后端；用 `npx vitest run web/src/pages/<page>` 单独跑。
- 规则执行器每条规则至少一个"命中 + 不命中"最小图（spec 22）；UBO 额外一个环形持股用例。
- 迁移往返：`packages/nexus-common/tests/integration/test_planner_migrations.py`（已有）覆盖 0002 的 up→down→up。
- 新增的契约测试：`contracts/tests/test_m2m4_contracts.py`（本任务产出；见"已知缺口 2"）。

## 8. 用户需要本人操作的步骤（都有降级路径）

| 步骤 | 谁做 | 不做时的降级 |
|---|---|---|
| 填企查查 key（`.env` 的 `NEXUS_QCC_API_KEY`） | 用户 | `qcc_mcp` 层 `skipped(disabled)`，其余层照常；测试用 fake，不依赖 key |
| 安装 `vllm-metal` 并 `make vllm` | 用户 | 公开资料走 DeepSeek；私有资料抛 `LOCAL_MODEL_UNAVAILABLE`（L4），不回退云端 |
| 跑 LoRA 训练 | 用户 | 不训练；`model_versions` 只有底座，E3/E4 报告写"未训练" |
| 启用 Docker Desktop Kubernetes + Kuboard | 用户 | 只用 compose；`kustomize build` 静态测试仍通过 |
| Keycloak / OPA / Nacos / Prometheus / Grafana | compose profile | `auth`/`ops` profile 不起时，`NEXUS_AUTH_MODE=dev`、`NEXUS_OPA_MODE=off`、降级等级取 Redis/默认值 |
