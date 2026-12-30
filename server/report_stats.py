#!/usr/bin/env python3
"""每日统计管线：轮转 news-update.jsonl → 聚合 → markdown 报表 → push 私有仓。

cron（VPS，root）:
  0 0 * * * /usr/bin/python3 /data1/htdocs/zhuikan.net/server/report_stats.py >> /tmp/zhuikan-stats.log 2>&1

流程:
  1. mv /data1/log/nginx/news-update.jsonl → news-update.jsonl.<UTC 轮转时刻>
     + `docker exec nginx nginx -s reopen`（nginx 重开 fd，不写稀疏洞）
     切片按轮转时刻命名——同日多次运行不撞名、不覆盖
  2. 解析 live + 全部切片的 /v1/check 行：args 里的 pkg/version/companions 即上报数据；
     每行按自己的时间戳 t 归入北京自然日（归属不依赖跑批时刻/时区环境）
  3. state.db（报表仓内 .gitignore 的工作状态）：seen(key, first_day) 追踪首装，
     first_day = 该记录所在北京日
  4. 每个有数据的北京日渲染 reports/YYYY-MM-DD.md（当天标"进行中"）；
     同步归并 ISO 周报 reports/weekly/YYYY-Www.md 与自然月报 reports/monthly/YYYY-MM.md
     （跨日去重独立用户；已结束且数据超出留存期的周期冻结定稿）
     + 更新 README 索引 → git add/commit/push

幂等：内容无变化时 git 无 diff 不 commit；同日任意次运行安全。
"""
import fcntl
import hashlib
import hmac
import json
import os
import re
import sqlite3
import subprocess
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

# 报表口径固定北京时间：cron 按本机 CST 00:00 触发（=UTC 16:00），切片窗口正好是一个
# 北京自然日；day 必须同样按 CST 算——cron 进程 TZ 可能是 UTC（曾导致命名晚一天）。
CST = ZoneInfo("Asia/Shanghai")

LOG_DIR = "/data1/log/nginx"
LOG_FILE = os.path.join(LOG_DIR, "news-update.jsonl")
NGINX_CONTAINER = "nginx"
STATS_REPO = "/data1/service/zhuikan-stats"  # 私有仓 checkout（deploy key 可写）
KEEP_DAYS = 180  # 轮转出的 .jsonl 保留天数（对齐隐私承诺"留存不超过 180 天"）
# 上报签名 key——与 dsh-rss-news-daily/src/update-check.ts 的 REPORT_KEY 一致。
# 公开源码内：防随手伪造/扫描噪音，不防逆向。
REPORT_KEY = "9f4c2d7a1e5b83f60c4a9d2e7b153f8c6a0d4e9b2f7a5c3d8e1b6f0a4c9d2e7b"

# RetroVid 桌面端更新检查统计——数据源不是 nginx 日志而是 zhuikan-api 的
# SQLite（同机 WAL，并发读安全）。验签口径 rv1——key 与 RetroVid 客户端二进制内一致
RETROVID_DB = os.environ.get("STATS_RETROVID_DB", "/data1/service/zhuikan-api/zhuikan.db")


def verify_token(q: dict) -> bool:
    """复算 t=v1.<hmac16>：hmac(v1|iid|d|pkg|version|companions)。"""
    iid, d, t = q.get("iid", [""])[0], q.get("d", [""])[0], q.get("t", [""])[0]
    if not iid or not t.startswith("v1."):
        return False
    canon = "v1|%s|%s|%s|%s|%s" % (
        iid, d, q.get("pkg", [""])[0], q.get("version", [""])[0], q.get("companions", [""])[0])
    sig = hmac.new(REPORT_KEY.encode(), canon.encode(), hashlib.sha256).hexdigest()[:16]
    return hmac.compare_digest(t, f"v1.{sig}")


def run(*args: str) -> str:
    return subprocess.run(args, capture_output=True, text=True, check=True).stdout.strip()


def rotate() -> str | None:
    """mv 当前 jsonl 为 .<UTC 轮转时刻> 切片，通知 nginx 重开日志。返回切片路径（空则 None）。
    按时刻命名——同日多次运行不撞名不覆盖；内容归属由记录自身时间戳决定，切片名只是标识。"""
    if not os.path.exists(LOG_FILE) or os.path.getsize(LOG_FILE) == 0:
        return None
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
    sliced, n = f"{LOG_FILE}.{ts}", 2
    while os.path.exists(sliced):
        sliced, n = f"{LOG_FILE}.{ts}.{n}", n + 1
    os.replace(LOG_FILE, sliced)
    run("docker", "exec", NGINX_CONTAINER, "nginx", "-s", "reopen")
    return sliced


def parse_reports(path: str) -> list[dict]:
    """解 jsonl；只取 /v1/check 的 GET，args → {pkg,version,companions}。"""
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("uri") not in ("/v1/check", "/latest.json") or rec.get("m") != "GET":
                continue  # /latest.json 兼容旧 conf（try_files 内部重写把 uri 改成了文件名）
            q = parse_qs(rec.get("args", ""))
            pkg, ver = (q.get("pkg", [""])[0], q.get("version", [""])[0])
            if not pkg or not ver:
                continue  # 没带上报字段的探测请求（healthz 式的 curl）不算装机
            comp = {}
            raw = q.get("companions", [""])[0]
            if raw:
                try:
                    comp = {k: str(v) for k, v in json.loads(raw).items()}
                except (json.JSONDecodeError, AttributeError):
                    pass
            iid = q.get("iid", [""])[0]
            verified = verify_token(q)
            # 去重 key：验签通过的 iid 优先（精确到装机），否则回落真实 IP
            key = f"iid:{iid}" if (iid and verified) else f"ip:{rec.get('ip', '-')}"
            out.append({"ip": rec.get("ip", "-"), "iid": iid, "verified": verified, "key": key,
                        "pkg": pkg, "version": ver, "companions": comp, "t": rec.get("t", "")})
    return out


def cst_day(t: str) -> str | None:
    """日志时间戳 → 北京自然日（YYYY-MM-DD）；解析失败返回 None。"""
    try:
        return datetime.fromisoformat(t.replace("Z", "+00:00")).astimezone(CST).date().isoformat()
    except ValueError:
        return None


def log_sources() -> list[str]:
    """live + 全部轮转切片（每行只存在于其中一个文件，不会重复计数）。"""
    out = [LOG_FILE] if os.path.exists(LOG_FILE) else []
    out += sorted(os.path.join(LOG_DIR, n) for n in os.listdir(LOG_DIR)
                  if n.startswith("news-update.jsonl."))
    return out


def update_seen(db: sqlite3.Connection, keys: set[str], day: str) -> None:
    """登记某日独立安装 key（iid: 或 ip: 前缀），first_day = 该记录所在北京日。"""
    db.execute("CREATE TABLE IF NOT EXISTS seen (ip TEXT PRIMARY KEY, first_day TEXT)")
    db.execute("UPDATE seen SET ip = 'ip:' || ip WHERE ip NOT LIKE '%:%'")  # 存量裸 IP 一次性迁移
    db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    if not db.execute("SELECT 1 FROM meta WHERE k = 'first_day_fix'").fetchone():
        # 历史命名 bug（UTC 口径 today-1，比内容的北京日晚一天）污染的 first_day 一次性 +1 修正
        db.execute("UPDATE seen SET first_day = date(first_day, '+1 day')")
        db.execute("INSERT INTO meta VALUES ('first_day_fix', '1')")
    have = {r[0] for r in db.execute("SELECT ip FROM seen")}
    db.executemany("INSERT OR IGNORE INTO seen VALUES (?, ?)", [(k, day) for k in keys - have])
    # 自愈：key 在 day 出现但 first_day 更晚（历史偏移/迁移过冲）→ 压回证据日
    db.executemany("UPDATE seen SET first_day = MIN(first_day, ?) WHERE ip = ? AND first_day > ?",
                   [(day, k, day) for k in keys])
    db.commit()


def first_day_map(db: sqlite3.Connection) -> dict[str, str]:
    """key(iid:/ip:) → 首见北京日；脏 first_day 行剔除，不炸渲染。"""
    return {k: d for k, d in db.execute("SELECT ip, first_day FROM seen")
            if d and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)}


def _uniq(reports: list[dict]) -> list[dict]:
    """按去重 key 取每装机最后一次上报。"""
    by_key: dict = {}
    for r in sorted(reports, key=lambda x: x["t"]):
        by_key[r["key"]] = r
    return list(by_key.values())


def _cell(v) -> str:
    """markdown 单元格消毒——pkg/version/companions 来自外部 query，可伪造 | 和换行炸表。"""
    return str(v).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _table(counter: Counter, c1: str, c2: str) -> str:
    if not counter:
        return "_无数据_\n"
    rows = "\n".join(f"| {_cell(k[0])} | {_cell(k[1])} | {n} |" for k, n in counter.most_common())
    return f"| {c1} | {c2} | 人数 |\n|---|---|---|\n{rows}\n"


def _cc_table(uniq: list[dict]) -> str:
    cc = Counter(len(r["companions"]) for r in uniq)
    if not cc:
        return "_无数据_\n"
    rows = "\n".join(f"| {n} 个伴随插件 | {c} |" for n, c in sorted(cc.items()))
    return f"| 伴随插件个数 | 人数 |\n|---|---|\n{rows}\n"


def _dists_section(uniq: list[dict]) -> str:
    pv = Counter((r["pkg"], r["version"]) for r in uniq)
    cv = Counter((n, v) for r in uniq for n, v in r["companions"].items())
    return f"""## 版本分布（独立用户数）

{_table(pv, "pkg", "version")}
## 伴随插件装配（独立用户数）

{_table(cv, "companion", "version")}
## 每人装配的伴随插件个数

{_cc_table(uniq)}"""


def _period_counts(recs: list[dict], fd: dict[str, str], ss: str, se: str) -> tuple[int, int, int]:
    """(新装, 老用户, 总活跃)：区间内去重 key，first_day 落在 [ss,se] 计新装。"""
    keys = {r["key"] for r in recs}
    new = sum(1 for k in keys if ss <= fd.get(k, "") <= se)
    return new, len(keys) - new, len(keys)


def render(day: str, reports: list[dict], fd: dict[str, str],
           partial: bool = False, summary: list[tuple] | None = None) -> str:
    keys = {r["key"] for r in reports}
    verified_n = sum(1 for r in reports if r["verified"])
    uniq = _uniq(reports)
    new_ev = sum(1 for k in keys if fd.get(k) == day)      # 证据口径：当日数据内首见
    db_day = sum(1 for d in fd.values() if d == day)       # db 口径：含切片已覆盖批次
    cum = sum(1 for d in fd.values() if d <= day)          # 截至当日累计装机（首见日 ≤ 当日）
    span = ""
    if reports:
        ts = sorted(r["t"] for r in reports if r["t"])
        if ts:
            span = f"（{ts[0][:19]}Z → {ts[-1][:19]}Z）"

    summary_md = ""
    if summary:
        rows = "\n".join(f"| {label} | {n} | {o} | {t} |" for label, n, o, t in summary)
        summary_md = f"""
## 汇总

| 周期 | 新装 | 老用户 | 总活跃 |
|---|---|---|---|
{rows}
"""

    return f"""# {day} 插件活跃日报{span}{'（进行中）' if partial else ''}

- 上报请求数：{len(reports)}（验签通过 {verified_n} · 无/无效签名 {len(reports) - verified_n}）
- 独立安装（iid 验签去重，无签名回落真实 IP）：**{len(keys)}**
- 第一天使用（新装）：**{new_ev}** · 回访：{len(keys) - new_ev}
- state.db 登记：当日新装 {db_day} · 截至当日累计装机 {cum}（含切片已覆盖批次）
{summary_md}
{_dists_section(uniq)}"""


def period_key(day: str) -> tuple[str, str]:
    """北京日 → (ISO 周 'YYYY-Www'，自然月 'YYYY-MM')。周一起，与北京习惯一致。"""
    iso = date.fromisoformat(day).isocalendar()
    return f"{iso.year}-W{iso.week:02d}", day[:7]


def period_span(key: str, kind: str) -> tuple[date, date]:
    """周期起止（北京自然日，含端点）。kind 'W'=ISO 周一~周日；'M'=自然月。"""
    if kind == "W":
        y, w = key.split("-W")
        start = date.fromisocalendar(int(y), int(w), 1)
        return start, start + timedelta(days=6)
    y, m = map(int, key.split("-"))
    start = date(y, m, 1)
    return start, date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)


def render_period(kind: str, key: str, day_map: dict[str, list[dict]],
                  fd: dict[str, str], today: date) -> str:
    """周/月报：跨日独立用户去重 + 按日分布。day_map={北京日: 当日记录}。"""
    start, end = period_span(key, kind)
    ss, se = start.isoformat(), end.isoformat()
    days = sorted(d for d in day_map if ss <= d <= se)
    recs = [r for d in days for r in day_map[d]]
    keys = {r["key"] for r in recs}
    verified_n = sum(1 for r in recs if r["verified"])
    uniq = _uniq(recs)
    new_ev = sum(1 for k in keys if ss <= fd.get(k, "") <= se)   # 证据口径
    db_n = sum(1 for d in fd.values() if ss <= d <= se)          # db 口径（含已覆盖批次）
    cum = sum(1 for d in fd.values() if d <= se)                 # 截至期末累计装机
    partial = start <= today <= end
    elapsed = (min(end, today) - start).days + 1  # 期内已过天数（有数据天数可小于它=当天零上报或已过期）
    day_rows = "\n".join(
        f"| {d} | {len(day_map[d])} | {len({r['key'] for r in day_map[d]})} | "
        f"{sum(1 for k in {r['key'] for r in day_map[d]} if fd.get(k) == d)} |"
        for d in days)
    label = "周报" if kind == "W" else "月报"

    return f"""# {key} 插件活跃{label}（{start} ~ {end} 北京时间）{'（进行中）' if partial else ''}

- 有数据天数：{len(days)}/{elapsed}
- 上报请求数：{len(recs)}（验签通过 {verified_n} · 无/无效签名 {len(recs) - verified_n}）
- 独立用户（iid 验签跨日去重，无签名回落真实 IP）：**{len(keys)}**
- 新装（期内首见）：**{new_ev}** · 回访：{len(keys) - new_ev}
- state.db 登记：期内新装 {db_n} · 截至期末累计装机 {cum}（含切片已覆盖批次）

## 按日分布

| 日期 | 上报数 | 独立用户 | 新装 |
|---|---|---|---|
{day_rows}

{_dists_section(uniq)}"""


# ——— RetroVid 客户端报表（桌面端 v1.0.1 接入，Android 客户端同口径）———
# 与插件段的差异：数据源是 zhuikan-api SQLite 而非 nginx jsonl；维度是
# os/arch/lang 而非 companions；首装直接由全量表精确算（db 管道无切片覆盖问题）。
# 桌面端写 retrovid_checks，Android 写独立表 retrovid_android_checks（专用端点）；
# 日报/周报/月报均按平台分开统计：PC（桌面端）与 Android 各自独立的新装/回访/
# 累计/按日分布/版本/平台/架构/语言统计，不再混算。


def load_retrovid(db_path: str) -> list[dict] | None:
    """读 retrovid_checks + retrovid_android_checks 全量（日增量级小，全量直读）。
    北京日按 ts 重算（表内 day 列是 UTC 口径——报表全线统一北京时间）。

    返回 None = 数据源不可用（库文件缺失/读库失败/两表都不存在），调用方应
    安静跳过 retrovid 段；返回 [] = 数据源正常但确实 0 行（仍要渲染 0 数据日报）。"""
    if not os.path.exists(db_path):
        return None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        return None
    try:
        rows = []
        found = False
        for table in ("retrovid_checks", "retrovid_android_checks"):
            try:
                rows.extend(con.execute(
                    f"SELECT ts,iid,version,os,arch,lang,ip,sig_ok FROM {table}").fetchall())
                found = True
            except sqlite3.Error:
                continue  # 表还不存在（api 未部署新版）——继续另一张表
    finally:
        con.close()
    if not found:
        return None
    out = []
    for ts, iid, version, os_, arch, lang, ip, sig_ok in rows:
        try:
            day = datetime.fromtimestamp(ts, timezone.utc).astimezone(CST).date().isoformat()
        except (OSError, OverflowError, ValueError):
            continue
        verified = bool(sig_ok) and bool(iid)
        # 未签名记录的 ip: key 仅留作噪声调试线索——一切用户计数口径
        # （首装/独立用户/分布/汇总）都只消费 verified 记录，见 rv_render
        key = f"iid:{iid}" if verified else f"ip:{ip}"
        out.append({"key": key, "version": version or "?", "os": os_ or "?",
                    "arch": arch or "?", "lang": lang or "?", "verified": verified,
                    "day": day, "ts": ts})
    return out


_RV_PLATFORMS = (("desktop", "PC（桌面端）"), ("android", "Android"))


def rv_platform(rec: dict) -> str:
    """平台归属：Android 专用表 os=android；其余归桌面端（PC）。"""
    return "android" if (rec.get("os") or "").lower() == "android" else "desktop"


def rv_first_days(recs: list[dict]) -> dict[str, dict[str, str]]:
    """平台 → (key → 首见北京日)——全量表精确算，平台内独立去重。
    只统计验签记录——未签名噪声无 key 资格（否则 scanner 每个新 IP 都污染首装）。"""
    fd: dict[str, dict[str, str]] = {p: {} for p, _ in _RV_PLATFORMS}
    for r in sorted(recs, key=lambda x: x["ts"]):
        if r["verified"]:
            fd[rv_platform(r)].setdefault(r["key"], r["day"])
    return fd


def _rv_dists(uniq: list[dict]) -> str:
    pv = Counter(r["version"] for r in uniq)
    po = Counter(r["os"] for r in uniq)
    pa = Counter(r["arch"] for r in uniq)
    pl = Counter(r["lang"] for r in uniq)

    def t1(counter: Counter, c1: str) -> str:
        if not counter:
            return "_无数据_\n"
        rows = "\n".join(f"| {_cell(k)} | {n} |" for k, n in counter.most_common())
        return f"| {c1} | 人数 |\n|---|---|\n{rows}\n"

    return f"""### 版本分布（独立用户数）

{t1(pv, "version")}
### 平台分布（独立用户数）

{t1(po, "os")}
### 架构分布（独立用户数）

{t1(pa, "arch")}
### 语言分布（独立用户数）

{t1(pl, "lang")}"""


def rv_render(day: str, recs: list[dict], fd: dict[str, dict[str, str]],
              partial: bool, summaries: dict[str, list[tuple]] | None) -> str:
    # 用户口径只算验签记录（桌面端全版本天生签名，未签名=scanner/探测噪声，
    #  IP 回落计数会让每个换 IP 的 scanner 都冒充一个装机——插件管道遗留的
    #  legacy 无签名客户端问题在桌面端不存在，无需回落）。噪声仍在上行命中数可见
    verified_n = sum(1 for r in recs if r["verified"])
    parts = [
        f"# {day} RetroVid 活跃日报{'（进行中）' if partial else ''}",
        "",
        f"- 检查请求数：{len(recs)}（验签通过 {verified_n} · 无/无效签名 {len(recs) - verified_n}）",
    ]
    for platform, label in _RV_PLATFORMS:
        precs = [r for r in recs if rv_platform(r) == platform]
        signed = [r for r in precs if r["verified"]]
        keys = {r["key"] for r in signed}
        uniq = _uniq_rv(signed)
        fdp = fd.get(platform, {})
        new_ev = sum(1 for k in keys if fdp.get(k) == day)
        cum = sum(1 for fday in fdp.values() if fday <= day)
        summary = summaries.get(platform) if summaries else None
        summary_md = ""
        if summary:
            rows = "\n".join(f"| {row_label} | {n} | {o} | {t} |" for row_label, n, o, t in summary)
            summary_md = f"""
### 汇总

| 周期 | 新装 | 老用户 | 总活跃 |
|---|---|---|---|
{rows}
"""
        parts.extend([
            "",
            f"## {label}",
            "",
            f"- 检查请求数：{len(precs)}（验签通过 {len(signed)} · 无/无效签名 {len(precs) - len(signed)}）",
            f"- 独立安装（验签 iid 去重，未签名噪声不计入）：**{len(keys)}**",
            f"- 第一天使用（新装）：**{new_ev}** · 回访：{len(keys) - new_ev}",
            f"- 截至当日累计装机：**{cum}**",
            summary_md,
            _rv_dists(uniq),
        ])
    return "\n".join(parts)


def _uniq_rv(recs: list[dict]) -> list[dict]:
    by_key: dict = {}
    for r in sorted(recs, key=lambda x: x["ts"]):
        by_key[r["key"]] = r
    return list(by_key.values())


def rv_render_period(kind: str, key: str, day_map: dict[str, list[dict]],
                     fd: dict[str, dict[str, str]], today: date) -> str:
    start, end = period_span(key, kind)
    ss, se = start.isoformat(), end.isoformat()
    days = sorted(d for d in day_map if ss <= d <= se)
    data_days = [d for d in days if day_map[d]]  # 有记录的天（零数据日不计入）
    recs = [r for d in days for r in day_map[d]]
    verified_n = sum(1 for r in recs if r["verified"])
    partial = start <= today <= end
    elapsed = (min(end, today) - start).days + 1
    label = "周报" if kind == "W" else "月报"
    parts = [
        f"# {key} RetroVid 活跃{label}（{start} ~ {end} 北京时间）{'（进行中）' if partial else ''}",
        "",
        f"- 有数据天数：{len(data_days)}/{elapsed}",
        f"- 检查请求数：{len(recs)}（验签通过 {verified_n} · 无/无效签名 {len(recs) - verified_n}）",
    ]
    for platform, plabel in _RV_PLATFORMS:
        pday_map = {
            d: [r for r in day_map[d] if rv_platform(r) == platform]
            for d in days
        }
        precs = [r for d in days for r in pday_map[d]]
        signed = [r for r in precs if r["verified"]]
        keys = {r["key"] for r in signed}
        uniq = _uniq_rv(signed)
        fdp = fd.get(platform, {})
        new_ev = sum(1 for k in keys if ss <= fdp.get(k, "") <= se)
        cum = sum(1 for d in fdp.values() if d <= se)
        pdata_days = [d for d in days if pday_map[d]]
        day_rows = "\n".join(
            f"| {d} | {len(pday_map[d])} | {len({r['key'] for r in pday_map[d] if r['verified']})} | "
            f"{sum(1 for k in {r['key'] for r in pday_map[d] if r['verified']} if fdp.get(k) == d)} |"
            for d in days)
        parts.extend([
            "",
            f"## {plabel}",
            "",
            f"- 有数据天数：{len(pdata_days)}/{elapsed}",
            f"- 检查请求数：{len(precs)}（验签通过 {len(signed)} · 无/无效签名 {len(precs) - len(signed)}）",
            f"- 独立用户（验签 iid 跨日去重，未签名噪声不计入）：**{len(keys)}**",
            f"- 新装（期内首见）：**{new_ev}** · 回访：{len(keys) - new_ev}",
            f"- 截至期末累计装机：**{cum}**",
            "",
            "### 按日分布",
            "",
            "| 日期 | 检查数 | 独立用户 | 新装 |",
            "|---|---|---|---|",
            day_rows,
            "",
            _rv_dists(uniq),
        ])
    return "\n".join(parts)


def write_retrovid_reports(repo: str, today: str) -> int:
    """RetroVid 日/周/月报全链——数据源不可用安静跳过；数据源可用但某天
    0 行也照常渲染（返回渲染文件数）。"""
    recs = load_retrovid(RETROVID_DB)
    if recs is None:
        return 0
    fd = rv_first_days(recs)
    by_day: dict[str, list[dict]] = {}
    for r in recs:
        by_day.setdefault(r["day"], []).append(r)
    today_d = date.fromisoformat(today)
    # 零数据日也出报：从首个有数据日（库为空则今天）到今天的近 32 天窗口，
    # 补齐日历上每个缺失日（空记录列表）。这样当天 0 请求仍生成"进行中"日报，
    # 次日 00:00 cron 也能把昨天的 0 数据日重写成定稿。
    first_d = min((date.fromisoformat(d) for d in by_day), default=today_d)
    d_cursor = max(first_d, today_d - timedelta(days=32))
    while d_cursor <= today_d:
        by_day.setdefault(d_cursor.isoformat(), [])
        d_cursor += timedelta(days=1)
    rdir = os.path.join(repo, "reports", "retrovid")
    written = 0
    # 日报：只重渲近 32 天内的——更老的已冻结（数据不变渲染也不变）
    periods: dict[tuple[str, str], dict[str, list[dict]]] = {}
    for d, drecs in by_day.items():
        wk, mo = period_key(d)
        periods.setdefault(("W", wk), {})[d] = drecs
        periods.setdefault(("M", mo), {})[d] = drecs
        if (today_d - date.fromisoformat(d)).days > 32 and d != today:
            continue
        wrecs = [r for rr in periods[("W", wk)].values() for r in rr]
        mrecs = [r for rr in periods[("M", mo)].values() for r in rr]
        ws, we = (x.isoformat() for x in period_span(wk, "W"))
        ms, me = (x.isoformat() for x in period_span(mo, "M"))
        # _period_counts 与插件管道共享（插件刻意保留 IP 回落——legacy 无签名
        # 客户端真实存在）——retrovid 侧必须喂验签过滤后的记录，噪声不进汇总；
        # 每个平台各自独立计算新装/老用户/活跃，不跨平台去重。
        summaries: dict[str, list[tuple]] = {}
        for platform, _ in _RV_PLATFORMS:
            d_p = [r for r in drecs if rv_platform(r) == platform]
            w_p = [r for r in wrecs if rv_platform(r) == platform]
            m_p = [r for r in mrecs if rv_platform(r) == platform]
            fdp = fd.get(platform, {})
            summaries[platform] = [
                (f"当日 {d}",) + _period_counts([r for r in d_p if r["verified"]], fdp, d, d),
                (f"本周 {wk}",) + _period_counts([r for r in w_p if r["verified"]], fdp, ws, we),
                (f"本月 {mo}",) + _period_counts([r for r in m_p if r["verified"]], fdp, ms, me),
            ]
        os.makedirs(rdir, exist_ok=True)
        with open(os.path.join(rdir, f"{d}.md"), "w", encoding="utf-8") as f:
            f.write(rv_render(d, drecs, fd, partial=(d == today), summaries=summaries))
        written += 1
    # 周/月报：同款冻结纪律
    freeze_before = today_d - timedelta(days=KEEP_DAYS)
    for (kind, key), day_map in sorted(periods.items()):
        start, end = period_span(key, kind)
        sub = "weekly" if kind == "W" else "monthly"
        out = os.path.join(rdir, sub, f"{key}.md")
        if os.path.exists(out) and end < today_d and start < freeze_before:
            continue
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            f.write(rv_render_period(kind, key, day_map, fd, today_d))
        written += 1
    return written


def update_index(repo: str) -> None:
    """README 索引：扫 reports/ 全量重建（月报/周报/日报三段，新→旧）。"""
    rdir = os.path.join(repo, "reports")

    def entries(sub: str, pat: str) -> list[str]:
        d = os.path.join(rdir, sub)
        names = [n for n in os.listdir(d) if re.fullmatch(pat, n)] if os.path.isdir(d) else []
        return [f"- [{n[:-3]}](reports/{sub}{n})" for n in sorted(names, reverse=True)]

    head = "# zhuikan-stats\n\n插件更新检查端点的聚合报表（自动生成；日/周/月口径，日期均为北京时间）。\n"
    body = ""
    for title, sub, pat in (("月报", "monthly/", r"\d{4}-\d{2}\.md"),
                            ("周报", "weekly/", r"\d{4}-W\d{2}\.md"),
                            ("日报", "", r"\d{4}-\d{2}-\d{2}\.md")):
        e = entries(sub, pat)
        if e:
            body += f"\n## {title}\n\n" + "\n".join(e) + "\n"
    # RetroVid 客户端报表段（桌面端 + Android）——同构三档，目录在 reports/retrovid/ 下
    rv = ""
    for title, sub, pat in (("RetroVid 月报", "retrovid/monthly/", r"\d{4}-\d{2}\.md"),
                            ("RetroVid 周报", "retrovid/weekly/", r"\d{4}-W\d{2}\.md"),
                            ("RetroVid 日报", "retrovid/", r"\d{4}-\d{2}-\d{2}\.md")):
        e = entries(sub, pat)
        if e:
            rv += f"\n## {title}\n\n" + "\n".join(e) + "\n"
    with open(os.path.join(repo, "README.md"), "w", encoding="utf-8") as f:
        f.write(head + body + rv)


def publish(repo: str, day: str) -> None:
    gi = os.path.join(repo, ".gitignore")
    if not os.path.exists(gi):
        with open(gi, "w", encoding="utf-8") as f:
            f.write("state.db*\n*.tmp\n")  # * 覆盖 sqlite 崩溃残留的 -journal/-wal/-shm
    # 远端可能收到外部提交（如 zhuikan-stats 的 stats-refresh.yml workflow）——
    # 先 rebase 同步再提交推送，避免 VPS checkout 落后导致 non-fast-forward。
    run("git", "-C", repo, "pull", "--rebase", "--autostash", "-q")
    run("git", "-C", repo, "add", "-A")
    if not run("git", "-C", repo, "status", "--porcelain"):
        print(f"{day}: no changes, skip push")
        return
    run("git", "-C", repo, "-c", "user.name=zhuikan-stats-bot", "-c", "user.email=bot@zhuikan.net",
        "commit", "-q", "-m", f"report {day}")
    run("git", "-C", repo, "push", "-q")
    print(f"{day}: report pushed")


def _run() -> int:
    today = datetime.now(CST).date().isoformat()
    repo = os.environ.get("STATS_REPO", STATS_REPO)
    if not os.path.isdir(os.path.join(repo, ".git")):
        print(f"stats repo missing: {repo}（先 clone 私有仓并配 deploy key）", file=sys.stderr)
        return 1

    rotate()  # live → .<轮转时刻> 切片 + nginx reopen；live 不存在/为空则跳过
    by_day: dict[str, list[dict]] = {}
    for src in log_sources():
        mday = datetime.fromtimestamp(os.path.getmtime(src), CST).date().isoformat()  # t 解析失败的兜底归属日
        for r in parse_reports(src):
            by_day.setdefault(cst_day(r["t"]) or mday, []).append(r)
    if not by_day:
        print(f"{today}: no plugin report data, skip plugin section")
    rv_n = 0
    if not by_day:
        # 插件无数据不阻塞 RetroVid 段——两数据源独立裁决（同一 cron 便车）
        rv_n = write_retrovid_reports(repo, today)
        if rv_n:
            print(f"{today}: retrovid reports written: {rv_n}")
            update_index(repo)
            publish(repo, today)
        return 0

    db = sqlite3.connect(os.path.join(repo, "state.db"))
    try:
        for d, recs in sorted(by_day.items()):
            update_seen(db, {r["key"] for r in recs}, d)
        fd_map = first_day_map(db)
    finally:
        db.close()

    # 周/月归并前置——日报的"当日/本周/本月"汇总表要用周期数据
    periods: dict[tuple[str, str], dict[str, list[dict]]] = {}
    for d, recs in by_day.items():
        wk, mo = period_key(d)
        periods.setdefault(("W", wk), {})[d] = recs
        periods.setdefault(("M", mo), {})[d] = recs

    today_d = date.fromisoformat(today)
    os.makedirs(os.path.join(repo, "reports"), exist_ok=True)
    for d, recs in sorted(by_day.items()):
        wk, mo = period_key(d)
        ws, we = (x.isoformat() for x in period_span(wk, "W"))
        ms, me = (x.isoformat() for x in period_span(mo, "M"))
        wrecs = [r for rr in periods[("W", wk)].values() for r in rr]
        mrecs = [r for rr in periods[("M", mo)].values() for r in rr]
        summary = [(f"当日 {d}",) + _period_counts(recs, fd_map, d, d),
                   (f"本周 {wk}",) + _period_counts(wrecs, fd_map, ws, we),
                   (f"本月 {mo}",) + _period_counts(mrecs, fd_map, ms, me)]
        with open(os.path.join(repo, "reports", f"{d}.md"), "w", encoding="utf-8") as f:
            f.write(render(d, recs, fd_map, partial=(d == today), summary=summary))

    # 周/月报：已结束且起点已超出留存期的周期冻结不重渲——
    # 否则早期切片被 90 天清理后，重渲会让定稿周期报表越算越小。缺失文件仍渲一次（如实标覆盖天数）。
    freeze_before = today_d - timedelta(days=KEEP_DAYS)
    for (kind, key), day_map in sorted(periods.items()):
        start, end = period_span(key, kind)
        sub = "weekly" if kind == "W" else "monthly"
        out = os.path.join(repo, "reports", sub, f"{key}.md")
        if os.path.exists(out) and end < today_d and start < freeze_before:
            continue
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            f.write(render_period(kind, key, day_map, fd_map, today_d))
    rv_n = write_retrovid_reports(repo, today)
    if rv_n:
        print(f"{today}: retrovid reports written: {rv_n}")
    update_index(repo)
    publish(repo, today)

    # 清理过期切片（隐私承诺 180 天留存）
    cutoff = datetime.now().timestamp() - KEEP_DAYS * 86400
    for name in os.listdir(LOG_DIR):
        p = os.path.join(LOG_DIR, name)
        if name.startswith("news-update.jsonl.") and os.path.getmtime(p) < cutoff:
            os.remove(p)
    return 0


def main() -> int:
    """串行化入口：每日 cron 与 POST /stats-refresh 手动刷新可能撞车，
    并发轮转日志/写报表/git push 会互相破坏——非阻塞锁让后来者安静跳过。"""
    with open("/tmp/zhuikan-stats.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("another report_stats run is in progress, skip", file=sys.stderr)
            return 0
        return _run()


if __name__ == "__main__":
    sys.exit(main())
