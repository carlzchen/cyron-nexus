# 合成数据生成器（T35）

```bash
python -m scripts.synthetic.generate --out DIR --seed 42
# E9 数据集使用 20 个正/负样本：
python -m scripts.synthetic.generate --out DIR --seed 42 --patterns-per-type 20
```

所有生成物都是虚构数据，文件名以 `synthetic_` 开头，文档首页和元数据都带 `合成数据` 标记。
不写入任何真实公司、个人、身份证号或手机号。

## 产物

| 文件 | 类型 | 说明 |
|---|---|---|
| `synthetic_bank_a_statement.xlsx` | 银行流水 | 借贷分列；日期 `20240105`；A 银行 |
| `synthetic_bank_b_statement.csv` | 银行流水 | 单列带符号金额；日期 `2024/1/5`；B 银行 |
| `synthetic_bank_c_statement.xlsx` | 银行流水 | 收入/支出方向列；日期 `2024年1月5日`；C 银行 |
| `synthetic_contract_*.pdf` / `.docx` | 合同 | 单价、信用期、结算方式；含 PV-06 正/负样本 |
| `synthetic_visit_pv07_*.docx` | 走访记录 | 含 PV-07 地址重合正/负样本 |
| `synthetic_confirmation_*.pdf` | 函证 | 函证对象、金额、回函结论 |
| `synthetic_manifest.json` | manifest | 每个文件的 SHA-256、植入模式、正负标记、行号 |

三份流水都包含 PV-01～PV-05 的 `patterns_per_type` 个正样本和负样本；余额不连续行每份至少 1 行，
行号记录在 manifest 的 `files[].balance_break_rows`（1 起的表格行/CSV 物理行号）。

## 可复现性

- 固定 seed 下字节完全一致；XLSX/DOCX 的 zip 时间戳与 `core.xml` 的 `modified` 被重写为固定值，
  PDF 的 MuPDF trailer `/ID` 也被替换为固定值。
- `manifest.json` 记录每个数据文件的 `sha256`（manifest 自身不记录自身哈希）。
- 输出目录已存在时，只删除以 `synthetic_` 开头的文件，其他文件保留。

## 测试

```bash
uv run --all-packages --frozen pytest scripts/synthetic/tests/test_generate.py
uv run --all-packages --frozen ruff check scripts/synthetic
```
