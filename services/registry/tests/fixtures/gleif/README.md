# GLEIF（LEI 与母子关系）接口样本

**2026-10-26 从 `https://api.gleif.org/api/v1` 录制的真实响应**（T30 录制）。请求头只需
`Accept: application/vnd.api+json`。GLEIF 是 JSON:API 格式：数据在 `data`，分页在 `meta.pagination`。

| 文件 | 请求 |
|---|---|
| `real_search_fulltext_nestle.json` | `GET /lei-records?filter[fulltext]=Nestle&page[size]=6`（`filter[entity.legalName]` 是**精确匹配**，用 `Tencent Holdings` 查不到；模糊查询必须用 `filter[fulltext]`） |
| `real_lei_549300ZHRXVJK0XLDL63.json` | `GET /lei-records/549300ZHRXVJK0XLDL63`（NESTLÉ OPERATIONAL SERVICES WORLDWIDE SA） |
| `real_direct_parent_549300ZHRXVJK0XLDL63.json` | `GET /lei-records/549300ZHRXVJK0XLDL63/direct-parent`（直接母公司 = SOCIÉTÉ DES PRODUITS NESTLÉ S.A.） |
| `real_ultimate_parent_549300ZHRXVJK0XLDL63.json` | `GET /lei-records/549300ZHRXVJK0XLDL63/ultimate-parent`（最终母公司 = NESTLÉ S.A.） |

## 为什么要 Nestlé 而不是中国公司

GLEIF 的 Level 2（谁拥有谁）数据只覆盖**自愿报送**的实体。实测调了三家腾讯系港/欧公司
（`254900R2298R0IPO6I46`、`254900NZ7GVLBKY24I10`、`254900G2KBW2GMLYAS29`）的
`direct-parent` / `ultimate-parent`，全部返回
`{"errors":[{"status":"404","title":"Resource not found","detail":"Related resource not found"}]}`——
这是**真实响应**，不是接口坏了，所以样本改用一家确实报送了母公司的瑞士公司。

## 采集器语义（写进 M3 GLEIF 层）

- `404` + `errors[].detail == "Related resource not found"` = **该实体没有可用的母公司数据**，
  记为 `skipped(not_applicable)`，不重试、不报错。
- `filter[entity.legalName]` 精确匹配，可能返回 0 条；中文名、简称、曾用名都先走 `fulltext`，
  取回候选后**只用 `uscc`/`lei`/`hk_cr_no` 合并**（spec 12），不按名称合并。
- 每条 `registry_facts(fact_kind='parent')` 的 `payload.relation` 取 `direct` / `ultimate`，
  `payload.parent_lei` 取母公司 LEI；`valid_until = queried_at + 30 天`。
