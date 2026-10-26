# 内置底稿模板资产（T39）

四个内置模板，每个目录一份 `template.docx` + 一份 `mapping.yaml`：

| code | 用途 |
|---|---|
| `sac_ipo` | 中证协保荐业务工作底稿（5-12 关联方及关联交易、3-8 银行流水、1-1-4、1-6、2-2-6-5、2-2-11-3、2-3-4-5、2-3-7-3） |
| `cicpa_1323` | 审计准则第 1323 号第 29 条三要素（关联方名称、关系性质、交易类型和要素） |
| `kyb_ubo` | 对公客户受益所有人识别表（姓名、持股比例、控制方式、路径、证件信息、结论完整性） |
| `generic_dd` | 通用尽职调查报告 |

mapping 是渲染器的唯一输入：docx 里的标题、占位符、表头全部由 `build.py` 从 mapping 生成，
因此 docx 不可能和 mapping 漂移。

## 重新生成 docx

```bash
python -m nexus_agent.templates.build          # 写回各模板目录
python -c 'from nexus_agent.templates.build import build_all; build_all()'
```

`build.py` 只依赖 `python-docx`（由锁文件中的 python-docx 包提供）。生成的 docx 不包含任何
默认结论文字，尤其不能出现“未发现”：空结果由渲染层填“经核查未发现”（spec §7 边界 11）。

## 占位符

| 占位符 | 含义 |
|---|---|
| `{{ project.title }}` | 项目标题 |
| `{{ manifest.template_version }}` | manifest 里的模板版本 |
| `{{ item["<code>"].body }}` | 目录项正文/叙述（LLM 生成或程序生成，再逐字校验） |
| `{{ item["<code>"].status }}` | 目录项状态：已生成 / 需人工补充 / 不适用 |
| `{{ item["<code>"].reason }}` | “需人工补充”或“不适用”的原因，必填 |

**为什么用 `item["5-12-14-1"]` 而不是 `item.5-12-14-1`**：中证协编号以数字开头且含连字符，
Jinja 的点号属性名不接受这种 token（`item.5-12-14-1.body` 会被解析成减法），docxtpl 渲染会直接
报语法错误。方括号下标是 Jinja 的合法写法，同时保留官方编号原样。渲染时 context 的形状是：

```python
{
    "project": {"title": "..."},
    "manifest": {"template_version": "1.0.0"},
    "item": {
        "5-12-14-1": {"body": "...", "status": "已生成", "reason": ""},
        "ubo-owners": {"body": "...", "status": "已生成", "reason": "", "rows": [...]},
    },
}
```

## mapping.yaml 字段

机器可读定义见本目录的 `template-mapping.schema.json`（JSON Schema 2020-12）。
任务条目引用的 `contracts/types/template-mapping.schema.json` 目前不存在于仓库，且 `contracts/`
不在本任务的 `owned_paths` 内；本目录的 schema 是当前可执行的权威定义，待规划者把它提升到
`contracts/types/` 后应删除本目录副本（见 `.pipeline/pr-body.md` 的遗留问题）。

| 字段 | 类型 | 说明 |
|---|---|---|
| `code` | string | 模板编码，必须等于目录名；`^[a-z0-9_]{2,40}$` |
| `kind` | enum | `sac_ipo` / `cicpa_1323` / `kyb_ubo` / `generic_dd` / `custom`（与 `contracts/openapi.yaml#/components/schemas/TemplateKind` 一致） |
| `name` | string | 展示名称 |
| `version` | string | `1.0.0` 形式；渲染时写入 `manifest.template_version` |
| `description` | string | 可选说明 |
| `items[]` | array | 目录项，按 `sort_order` 渲染 |

`items[]`：

| 字段 | 必填 | 说明 |
|---|---|---|
| `code` | 是 | 官方目录编号（`5-12-14-1`）或稳定 slug（`ubo-owners`）；同一 mapping 内唯一 |
| `title` | 是 | 目录项标题 |
| `source` | 是 | `rule` / `fact_query` / `graph` / `manual`，声明该条目数据从哪来 |
| `when_missing` | 是 | `manual_required`（缺数据时标“需人工补充”）或 `not_applicable`（标“不适用”，仍须写原因） |
| `sort_order` | 是 | 非负整数，同一 mapping 内唯一 |
| `body` | 是 | 该条目正文的占位符，必须**逐字**等于 `item["<code>"].body` |
| `table` | 否 | 程序生成的表格（列见下）；行数据来自 `item["<code>"].rows` |

`table.columns[]`：

| 字段 | 必填 | 说明 |
|---|---|---|
| `key` | 是 | 行字典里的键（`^[a-z][a-z0-9_]*$`） |
| `label` | 是 | 表头文字；docx 表头必须与它逐字一致，渲染器按表头定位表格 |
| `default` | 否 | 行里缺该字段（KeyError / `None` / 空串）时填入的值。`kyb_ubo` 的证件号码列用 `待客户提供` |

## 渲染

```python
from nexus_agent.templates import TEMPLATES
from nexus_agent.templates.render import render_docx

asset = TEMPLATES["kyb_ubo"]
docx_bytes = render_docx(asset, context)
```

`render.py` 是预览/测试用的最小渲染器：按 mapping 的列默认值补齐表格行，再替换占位符。
生产导出（T56）可以直接用 docxtpl 渲染同一套占位符；表格仍由程序写行，不经过 LLM。

## 表头跨页重复

`build.py` 给每张表的首行写入 Word 的 `w:tblHeader`，表格跨页时表头自动重复。
测试会直接检查每个 docx 的第一行 `w:trPr/w:tblHeader`。

## docxtpl 依赖说明

任务条目写“python-docx 通过 docxtpl 依赖已在锁文件里”，但实际锁文件里只有 `python-docx`
（随 docling 进入锁），**没有 docxtpl**，`nexus-agent` 的 `pyproject.toml` 也没有声明它。
因此本模块不 import docxtpl：占位符提取用 python-docx 读段落文本（等价于
`DocxTemplate.get_undeclared_template_variables()`），预览渲染用 python-docx 直接改写 run。
T56 要复用 docxtpl 时需要规划者在 `services/agent/pyproject.toml` 增加依赖并更新锁文件
（本任务无 `allow_paths`，不能改依赖清单）。
