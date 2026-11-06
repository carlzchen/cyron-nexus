"""Quick report for an A-share listed company: public structured data only, no documents, no LLM.

Agents run concurrently and each times itself: basic profile, shareholders and controller, management,
insider dealing, then sanctions screening on every name found. Checks are deterministic so the same
company gives the same report every time. Typical wall time is a few seconds.
"""

from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx

from nexus_agent.service import screening
from nexus_common.errors import NexusError

F10 = "https://emweb.securities.eastmoney.com/PC_HSF10"
SUGGEST = "https://searchapi.eastmoney.com/api/suggest/get"
SUGGEST_TOKEN = "D43BF722C8E33BDC906FB84D85E326E8"  # noqa: S105 - public token embedded in eastmoney.com pages
HEADERS = {
    "User-Agent": "Mozilla/5.0 (CyronNexus quick report)",
    "Referer": "https://emweb.securities.eastmoney.com/",
}
_SUFFIX = re.compile(r"(股份有限公司|有限责任公司|有限公司|集团股份|股份)$")
_PLATFORM = re.compile(r"(合伙|有限合伙|持股平台|员工持股|资产管理计划|信托|私募)")
_MARKET = {"沪A": "SH", "深A": "SZ", "京A": "BJ", "科创板": "SH", "创业板": "SZ"}


def _get(http: httpx.Client, url: str, **params: Any) -> Any:
    response = http.get(url, params=params)
    response.raise_for_status()
    return response.json()


def resolve(http: httpx.Client, name: str) -> tuple[str, str, str]:
    """Company name or short name -> (market prefix, code, short name). A shares only."""
    tried = [name.strip()]
    short = _SUFFIX.sub("", name.strip())
    if short and short != tried[0]:
        tried.append(short)
    for query in tried:
        body = _get(http, SUGGEST, input=query, type=14, token=SUGGEST_TOKEN, count=8)
        for row in (body.get("QuotationCodeTable") or {}).get("Data") or []:
            market = _MARKET.get(str(row.get("SecurityTypeName")))
            if (
                market is None
                and str(row.get("Code", "")).startswith(("8", "4", "92"))
                and row.get("MktNum") == "0"
            ):
                market = "BJ"
            if market:
                return market, str(row["Code"]), str(row["Name"])
    raise NexusError("ISSUER_NOT_FOUND", f"未找到 A 股上市公司：{name}")


def _timed(fn: Any, *args: Any, **kwargs: Any) -> tuple[Any, float]:
    started = time.perf_counter()
    return fn(*args, **kwargs), round(time.perf_counter() - started, 2)


def _pct(value: Any) -> str:
    try:
        return f"{float(value):.2f}%"
    except (TypeError, ValueError):
        return ""


def _date(value: Any) -> str:
    return str(value or "")[:10]


def build(name: str, *, screening_path: Any = None) -> dict[str, Any]:
    started = time.perf_counter()
    with httpx.Client(timeout=12.0, headers=HEADERS, follow_redirects=True) as http:
        (market, code, short), t_resolve = _timed(resolve, http, name)
        sec = f"{market}{code}"
        with ThreadPoolExecutor(max_workers=3) as pool:
            survey_f = pool.submit(_timed, _get, http, f"{F10}/CompanySurvey/PageAjax", code=sec)
            holders_f = pool.submit(_timed, _get, http, f"{F10}/ShareholderResearch/PageAjax", code=sec)
            managers_f = pool.submit(_timed, _get, http, f"{F10}/CompanyManagement/PageAjax", code=sec)
            survey, t_survey = survey_f.result()
            holders, t_holders = holders_f.result()
            managers, t_managers = managers_f.result()

    info = (survey.get("jbzl") or [{}])[0]
    issue = (survey.get("fxxg") or [{}])[0]
    company = {
        "name": info.get("ORG_NAME") or short,
        "short_name": short,
        "code": f"{code}.{market}",
        "industry": info.get("EM2016") or info.get("INDUSTRYCSRC1") or "",
        "legal_person": info.get("LEGAL_PERSON") or "",
        "chairman": info.get("CHAIRMAN") or "",
        "president": info.get("PRESIDENT") or "",
        "reg_capital": info.get("REG_CAPITAL"),
        "reg_address": info.get("REG_ADDRESS") or "",
        "found_date": _date(issue.get("FOUND_DATE")),
        "listing_date": _date(issue.get("LISTING_DATE")),
        "employees": info.get("EMP_NUM"),
        "law_firm": info.get("LAW_FIRM") or "",
        "auditor": info.get("ACCOUNTFIRM_NAME") or "",
        "profile": (info.get("ORG_PROFILE") or "").strip()[:400],
    }
    top = holders.get("sdgd") or []
    as_of = _date(top[0].get("END_DATE")) if top else ""
    shareholders = [
        {
            "rank": str(row.get("HOLDER_RANK") or ""),
            "name": row.get("HOLDER_NAME") or "",
            "ratio": _pct(row.get("HOLD_NUM_RATIO")),
            "shares_type": row.get("SHARES_TYPE") or "",
            "change": str(row.get("HOLD_NUM_CHANGE") or ""),
        }
        for row in top
    ]
    controllers = [
        {"name": row.get("HOLDER_NAME") or "", "ratio": _pct(row.get("HOLD_RATIO"))}
        for row in holders.get("sjkzr") or []
    ]
    executives = [
        {
            "name": row.get("PERSON_NAME") or "",
            "position": row.get("POSITION") or "",
            "since": _date(row.get("INCUMBENT_TIME")),
            "hold": str(row.get("HOLD_NUM") or ""),
        }
        for row in managers.get("gglb") or []
    ]
    dealings = [
        {
            "date": _date(row.get("END_DATE")),
            "name": row.get("HOLDER_NAME") or "",
            "executive": row.get("EXECUTIVE_NAME") or "",
            "change": str(row.get("CHANGE_NUM") or ""),
            "price": str(row.get("AVERAGE_PRICE") or ""),
            "way": row.get("TRADE_WAY") or "",
        }
        for row in (managers.get("cgbd") or [])[:20]
    ]

    # Sanctions screening on every name the agents found.
    subjects = [screening.Subject(name=company["name"], role="发行人")]
    subjects += [screening.Subject(name=c["name"], role="实际控制人") for c in controllers if c["name"]]
    subjects += [screening.Subject(name=s["name"], role="前十大股东") for s in shareholders if s["name"]]
    subjects += [screening.Subject(name=e["name"], role="董监高") for e in executives if e["name"]]
    screen_started = time.perf_counter()
    try:
        result = screening.screen(subjects, path=screening_path)
        screened = {
            "available": True,
            "screened": result.screened,
            "list_date": result.list_date,
            "matches": [
                {
                    "name": m.subject.name,
                    "role": m.subject.role,
                    "listed_name": m.listed_name,
                    "datasets": m.datasets,
                    "score": round(m.score, 1),
                    "url": m.url,
                }
                for m in result.matches
            ],
        }
    except screening.ScreeningUnavailable as exc:
        screened = {"available": False, "screened": 0, "list_date": "", "matches": [], "reason": str(exc)}
    t_screen = round(time.perf_counter() - screen_started, 2)

    findings = _checks(company, shareholders, controllers, executives, dealings, screened)
    return {
        "company": company,
        "as_of": as_of,
        "shareholders": shareholders,
        "controllers": controllers,
        "executives": executives,
        "dealings": dealings,
        "screening": screened,
        "findings": findings,
        "agents": [
            {
                "name": "检索 Agent",
                "desc": "名称解析为证券代码",
                "seconds": t_resolve,
                "note": f"{code}.{market}",
            },
            {
                "name": "工商信息 Agent",
                "desc": "注册信息、法定代表人、中介机构",
                "seconds": t_survey,
                "note": company["industry"],
            },
            {
                "name": "股权 Agent",
                "desc": "前十大股东与实际控制人",
                "seconds": t_holders,
                "note": f"{len(shareholders)} 名股东",
            },
            {
                "name": "董监高 Agent",
                "desc": "高管名单与增减持",
                "seconds": t_managers,
                "note": f"{len(executives)} 人",
            },
            {
                "name": "制裁筛查 Agent",
                "desc": "OpenSanctions 名单比对",
                "seconds": t_screen,
                "note": f"{screened['screened']} 个名称",
            },
        ],
        "seconds": round(time.perf_counter() - started, 2),
        "sources": [
            f"{F10}/CompanySurvey/Index?code={sec}",
            f"{F10}/ShareholderResearch/Index?code={sec}",
            f"{F10}/CompanyManagement/Index?code={sec}",
        ],
    }


def _checks(
    company: dict[str, Any],
    shareholders: list[dict[str, str]],
    controllers: list[dict[str, str]],
    executives: list[dict[str, str]],
    dealings: list[dict[str, str]],
    screened: dict[str, Any],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if screened["matches"]:
        out.append(
            {
                "severity": "high",
                "code": "Q-01",
                "title": "命中制裁或观察名单",
                "subject": "、".join(sorted({m["name"] for m in screened["matches"]})),
                "why": "公司、实际控制人、前十大股东或董监高的名称与公开制裁/观察名单中的条目一致或高度相似。",
                "action": "人工核对证件号、国籍、出生日期等识别要素，排除同名；确认命中则按机构制裁合规流程上报。",
                "rows": [
                    {
                        "name": m["name"],
                        "role": m["role"],
                        "listed": m["listed_name"],
                        "datasets": m["datasets"],
                        "score": str(m["score"]),
                    }
                    for m in screened["matches"]
                ],
            }
        )
    holder_names = {s["name"] for s in shareholders}
    insiders = [e for e in executives if e["name"] in holder_names]
    if insiders:
        out.append(
            {
                "severity": "medium",
                "code": "Q-02",
                "title": "董监高直接位列前十大股东",
                "subject": "、".join(e["name"] for e in insiders),
                "why": "高管同时是重要股东，经营决策与股东利益高度重合，关联交易和资金占用需重点关注。",
                "action": "核查该高管控制的其他企业，与公司客户、供应商名单比对；关注其股份质押和减持安排。",
                "rows": [{"name": e["name"], "role": e["position"]} for e in insiders],
            }
        )
    platforms = [s for s in shareholders if _PLATFORM.search(s["name"])]
    if platforms:
        out.append(
            {
                "severity": "info",
                "code": "Q-03",
                "title": "前十大股东中有合伙企业、资管计划或持股平台",
                "subject": f"{len(platforms)} 名股东",
                "why": "此类股东背后的出资人不直接可见，需穿透识别最终受益人，确认是否存在一致行动或代持。",
                "action": "取得合伙协议或产品说明书，逐层穿透至自然人或国资主体，并核对私募基金备案。",
                "rows": [{"name": s["name"], "role": s["ratio"]} for s in platforms],
            }
        )
    if shareholders:
        try:
            top1 = float(shareholders[0]["ratio"].rstrip("%"))
        except ValueError:
            top1 = 0.0
        if top1 >= 50:
            out.append(
                {
                    "severity": "info",
                    "code": "Q-04",
                    "title": "第一大股东绝对控股",
                    "subject": f"{shareholders[0]['name']}（{shareholders[0]['ratio']}）",
                    "why": "第一大股东持股过半，对董事会和重大事项有决定权，需关注控股股东及其关联方与公司的交易。",
                    "action": "取得控股股东控制的企业清单，作为关联方核查底稿。",
                    "rows": [],
                }
            )
    sells = [d for d in dealings if d["change"].startswith("-")]
    if len(sells) >= 3:
        out.append(
            {
                "severity": "info",
                "code": "Q-05",
                "title": "董监高及其关联人近期多次减持",
                "subject": f"{len(sells)} 笔减持",
                "why": "集中减持可能反映内部人对经营前景的判断，也需核对是否符合减持新规和事先披露。",
                "action": "核对减持预披露公告，检查窗口期交易。",
                "rows": [{"name": d["name"], "role": f"{d['date']} {d['change']} 股"} for d in sells[:8]],
            }
        )
    if not controllers:
        out.append(
            {
                "severity": "info",
                "code": "Q-06",
                "title": "未披露实际控制人",
                "subject": company["short_name"],
                "why": "公司可能为无实际控制人结构，或数据源未覆盖；需从年报确认控制权认定依据。",
                "action": "查阅最近一期年报“控股股东及实际控制人情况”章节。",
                "rows": [],
            }
        )
    return out
