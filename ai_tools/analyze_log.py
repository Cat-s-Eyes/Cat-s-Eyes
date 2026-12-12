# analyze_log.py — 9단계: camera_ai.py 기록 파일(CSV) 요약
#
# camera_ai.py는 사진마다 data/ai_log_<날짜>.csv 에 한 줄씩 남긴다 (하루 수만 줄).
# 이 스크립트가 그 파일을 읽어서 9단계에서 볼 것을 정리한다.
#   ① 실행 개요   ② 속도   ③ 방문 목록   ④ 화장실 끊김(90초) 점검   ⑤ 뚜껑 위 앉기 의심
#   ⑥ 아슬아슬한 판정   ⑦ 알림·오류 (+ --db 를 주면 DB alerts 표도)
#
# 실행 예:
#   python ai_tools/analyze_log.py data/ai_log_2026-12-10.csv
#   python ai_tools/analyze_log.py "data/ai_log_*.csv" --db data/cat_care.db --md runs/분석.md
#
# CSV·DB·결과 파일은 data/, runs/ 에 두면 Git에 안 올라감 (공개 저장소)
import argparse
import csv
import glob
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

# ---------------- 판단 기준 (실제 기록을 보고 조정) ----------------
MAX_GAP_S = 3.0          # 사진 간격이 이보다 길면 느림 (계획서, camera_ai.MAX_GAP_S와 같음)
PAUSE_S = 60             # 사진이 이보다 오래 없으면 '멈춤' (카메라 끊김·프로그램 꺼짐)
LITTER_GAP_S = 90        # camera_ai.GAP_S["litter"] (화장실 끊김 허용)
LITTER_WARN_S = 75       # 화장실 방문 중 안 보인 시간이 이 이상이면 90초에 가까움 → ⚠️
SPLIT_S = 5 * 60         # 같은 구역 방문 사이가 이보다 짧으면 한 번이 쪼개졌을 수 있음
LID_MIN_S = 20           # 뚜껑 위 의심: 이 이상 머문 화장실 방문 중
LID_SEEN = 0.8           #   고양이가 보인 비율이 이 이상 (안에 들어가면 안 보여야 정상)
EDGE = (0.40, 0.50)      # 겨우 인정된 점수 (CSV에는 0.4 이상만 남음)
MEAL_DUP_S = 10 * 60     # 밥 알림 2개가 이 안에 있으면 중복
SHOW = 15                # 목록은 최대 이만큼만 보여 줌

ZONES = ("bowl", "litter")
KO = {"bowl": "밥그릇", "litter": "화장실"}


# ---------------- 읽기 ----------------
def num(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def load(paths):
    """CSV 여러 개 → (사진 줄 목록, 사건 줄 목록). 칸이 7개인 예전 파일도 읽음 (없는 칸은 None)"""
    photos, events = [], []
    for path in paths:
        with open(path, encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                try:
                    t = datetime.fromisoformat(r["time"])
                except (KeyError, TypeError, ValueError):
                    continue                                   # 깨진 줄(갑자기 꺼짐 등)은 건너뜀
                if r.get("source"):
                    photos.append({"t": t, "src": r["source"], "where": r.get("where") or "out",
                                   "bowl": num(r.get("bowl_score")), "litter": num(r.get("litter_score")),
                                   "ms": num(r.get("ms")), "loop": num(r.get("loop_ms")),
                                   "gap": num(r.get("gap_s"))})
                if r.get("event"):
                    events.append((t, r["event"]))
    photos.sort(key=lambda p: p["t"])
    events.sort(key=lambda e: e[0])
    return photos, events


def parse_visit(t, text):
    """'visit litter 07:00:00~07:01:30 90s (closed) counted' (앞에 'db_error … | '가 붙을 수 있음) → dict"""
    part = text.split("| ")[-1]
    if not part.startswith("visit "):
        return None
    w = part.split()
    try:
        zone, span, dur = w[1], w[2], float(w[3].rstrip("s"))
        a, b = span.split("~")
        left = datetime.combine(t.date(), datetime.strptime(b, "%H:%M:%S").time())
        if left > t:                                           # 자정을 넘긴 방문
            left -= timedelta(days=1)
        entered = left - timedelta(seconds=dur)
    except (IndexError, ValueError):
        return None
    return {"zone": zone, "entered": entered, "left": left, "dur": dur,
            "counted": "counted" in w, "closed": "(closed)" in part, "db_error": text.startswith("db_error")}


def pct(values, q):
    v = sorted(values)
    return v[min(len(v) - 1, int(q * len(v)))] if v else None


def hm(t):
    return f"{t:%m-%d %H:%M:%S}"


# ---------------- 항목별 정리 (각각 줄 목록을 돌려줌) ----------------
def s_overview(photos, events, files):
    out = ["## ① 실행 개요", ""]
    if not photos:
        return out + ["사진 줄이 없음", ""]
    span = photos[-1]["t"] - photos[0]["t"]
    pauses = [(a["t"], (b["t"] - a["t"]).total_seconds()) for a, b in zip(photos, photos[1:])
              if (b["t"] - a["t"]).total_seconds() > PAUSE_S]
    longest = max((s for _, s in pauses), default=0)
    notes = [e for _, e in events if e.startswith(("model", "camera_ok"))]
    warns = [e for _, e in events if e.startswith("camera_warn")]
    errors = [e for _, e in events if e.startswith("camera_error")]
    out += [f"| 항목 | 값 |", "|---|---|",
            f"| 파일 | {len(files)}개 |",
            f"| 기간 | {hm(photos[0]['t'])} ~ {hm(photos[-1]['t'])} ({span}) |",
            f"| 사진 | {len(photos):,}장 |",
            f"| 카메라·모델 | {' / '.join(sorted(set(notes))) or '기록 없음'} |",
            f"| 카메라 경고 / 끊김 | {len(warns)}번 / {len(errors)}번 |",
            f"| 멈춤 ({PAUSE_S}초 넘게 사진 없음) | {len(pauses)}번, 가장 긴 것 {longest:.0f}초 |", ""]
    ok = span >= timedelta(minutes=30) and longest <= PAUSE_S
    out.append(f"{'✅' if ok else '⚠️'} 30분 이상 멈춤 없이 (계획서): 실행 {span}, 가장 긴 멈춤 {longest:.0f}초")
    for t, s in pauses[:SHOW]:
        out.append(f"- 멈춤 {hm(t)}부터 {s:.0f}초")
    for w in sorted(set(warns))[:SHOW]:
        out.append(f"- ⚠️ {w}")
    return out + [""]


def s_speed(photos):
    out = ["## ② 속도", ""]
    loops = [p["loop"] for p in photos if p["loop"] is not None]
    gaps = [p for p in photos if p["gap"] is not None]
    if not loops:
        return out + ["처리 시간 칸이 없음 (예전 형식 파일)", ""]
    slow = [p for p in gaps if p["gap"] > MAX_GAP_S]
    g = [p["gap"] for p in gaps]
    out += ["| | 평균 | 95% | 최대 |", "|---|---|---|---|",
            f"| 처리 시간 (판정~사진 저장) | {sum(loops) / len(loops):.0f} ms | {pct(loops, .95):.0f} ms | {max(loops):.0f} ms |"]
    if g:
        out.append(f"| 사진 간격 | {sum(g) / len(g):.2f}초 | {pct(g, .95):.2f}초 | {max(g):.2f}초 |")
    out += ["", f"{'✅' if not slow else '⚠️'} 사진 간격 {MAX_GAP_S:g}초 넘음: {len(slow)}번"
            f" ({len(slow) / max(1, len(g)) * 100:.2f}%)"]
    for p in slow[:SHOW]:
        out.append(f"- {hm(p['t'])} 간격 {p['gap']:.1f}초 · 처리 {p['loop']:.0f} ms")
    return out + [""]


def s_visits(visits):
    out = ["## ③ 방문 목록", ""]
    for z in ZONES:
        vs = [v for v in visits if v["zone"] == z]
        out.append(f"- {KO[z]}: {len(vs)}번, 그중 횟수로 셈 {sum(v['counted'] for v in vs)}번")
    if not visits:
        return out + ["", "방문 기록 없음", ""]
    out += ["", "| 구역 | 들어옴 | 나감 | 머문 시간 | 횟수 | 비고 |", "|---|---|---|---|---|---|"]
    for v in visits:
        note = ", ".join(n for n, on in (("종료 시 저장", v["closed"]), ("DB 저장 실패", v["db_error"])) if on)
        out.append(f"| {KO.get(v['zone'], v['zone'])} | {hm(v['entered'])} | {v['left']:%H:%M:%S} | "
                   f"{v['dur']:.0f}초 | {'✅' if v['counted'] else '—'} | {note} |")
    return out + [""]


def litter_detail(v, photos):
    """화장실 방문 안의 사진들 → (보인 비율, 가장 길게 안 보인 초)"""
    inside = [p for p in photos if v["entered"] <= p["t"] <= v["left"]]
    seen = [p["t"] for p in inside if p["where"] == "litter"]
    ratio = len(seen) / len(inside) if inside else None
    longest = max(((b - a).total_seconds() for a, b in zip(seen, seen[1:])), default=0)
    return ratio, longest, len(inside)


def s_litter(visits, photos):
    out = [f"## ④ 화장실 끊김 점검 (끊김 허용 {LITTER_GAP_S}초)", ""]
    lv = [v for v in visits if v["zone"] == "litter"]
    if not lv:
        return out + ["화장실 방문 없음", ""], {}
    detail = {id(v): litter_detail(v, photos) for v in lv}
    near = [v for v in lv if detail[id(v)][1] >= LITTER_WARN_S]
    split = [(a, b) for a, b in zip(lv, lv[1:]) if (b["entered"] - a["left"]).total_seconds() < SPLIT_S]
    longest = max(d[1] for d in detail.values())
    out += [f"- 방문 중 가장 길게 안 보인 시간: {longest:.0f}초 (모든 화장실 방문 중)",
            f"{'✅' if not near else '⚠️'} {LITTER_WARN_S}초 이상 안 보인 방문: {len(near)}번 → 많으면 {LITTER_GAP_S}초가 빠듯함",
            f"{'✅' if not split else '⚠️'} 방문 사이 {SPLIT_S // 60}분 미만 (한 번이 쪼개졌을 수 있음): {len(split)}번"]
    for v in near[:SHOW]:
        out.append(f"- {hm(v['entered'])} {v['dur']:.0f}초 방문, 가장 길게 안 보임 {detail[id(v)][1]:.0f}초")
    for a, b in split[:SHOW]:
        out.append(f"- {hm(a['entered'])}({a['dur']:.0f}초) → {(b['entered'] - a['left']).total_seconds():.0f}초 뒤 "
                   f"{b['entered']:%H:%M:%S}({b['dur']:.0f}초)")
    return out + [""], detail


def s_lid(visits, detail):
    out = [f"## ⑤ 뚜껑 위 앉기 의심 ({LID_MIN_S}초 이상 방문 중 고양이가 {LID_SEEN:.0%} 이상 보임)", ""]
    lv = [v for v in visits if v["zone"] == "litter" and v["dur"] >= LID_MIN_S and id(v) in detail]
    sus = [v for v in lv if detail[id(v)][0] is not None and detail[id(v)][0] >= LID_SEEN]
    out.append(f"{'✅' if not sus else '⚠️'} 의심 {len(sus)}번 / {LID_MIN_S}초 이상 화장실 방문 {len(lv)}번"
               " (안에 들어가 볼일을 보면 대부분 안 보여야 정상)")
    for v in sus[:SHOW]:
        out.append(f"- {hm(v['entered'])} {v['dur']:.0f}초, 보인 비율 {detail[id(v)][0]:.0%}"
                   f"{' (횟수로 셈)' if v['counted'] else ''}")
    return out + [""]


def s_scores(photos):
    out = [f"## ⑥ 아슬아슬한 판정 (점수 {EDGE[0]:.2f}~{EDGE[1]:.2f}, CSV에는 0.4 이상만 남음)", ""]
    out += ["| 구역 | 인정된 사진 | 평균 점수 | 최저 | 아슬아슬 | 많은 시간대 |", "|---|---|---|---|---|---|"]
    for z in ZONES:
        sc = [(p["t"], p[z]) for p in photos if p[z] is not None]
        if not sc:
            out.append(f"| {KO[z]} | 0 | — | — | — | — |")
            continue
        edge = [t for t, s in sc if EDGE[0] <= s < EDGE[1]]
        hours = {}
        for t in edge:
            hours[t.hour] = hours.get(t.hour, 0) + 1
        top = ", ".join(f"{h:02d}시 {n}장" for h, n in sorted(hours.items(), key=lambda x: -x[1])[:3]) or "—"
        vals = [s for _, s in sc]
        out.append(f"| {KO[z]} | {len(sc):,} | {sum(vals) / len(vals):.2f} | {min(vals):.2f} | "
                   f"{len(edge):,} ({len(edge) / len(sc):.0%}) | {top} |")
    out.append("")
    out.append("- 아슬아슬이 많은 시간대(밤·역광)는 고양이를 놓칠 수 있음 → 그 시간 snapshot 확인")
    return out + [""]


def s_alerts(events, photos, db_path):
    out = ["## ⑦ 알림·오류", ""]
    alerts = [(t, e.split()[1]) for t, e in events if e.startswith("alert ")]
    kinds = {}
    for t, e in events:
        k = e.split()[0] if e else ""
        if k.startswith(("db_error", "snapshot_error", "zones_", "camera_warn", "camera_error")):
            kinds.setdefault(k, []).append((t, e))
    out.append(f"- camera_ai.py가 만든 알림: {len(alerts)}개 " +
               (", ".join(f"{hm(t)} {k}" for t, k in alerts[:SHOW]) if alerts else ""))
    out += ["", "| 기록 | 횟수 | 처음 |", "|---|---|---|"]
    for k in ("db_error", "snapshot_error", "camera_warn", "camera_error", "zones_start", "zones_changed", "zones_warn"):
        lst = kinds.get(k, [])
        first = f"{hm(lst[0][0])} {lst[0][1][:70]}" if lst else "—"
        out.append(f"| {k} | {len(lst)} | {first} |")
    out.append("")
    if db_path:
        out += db_alerts(db_path, photos)
    else:
        out.append("- DB 알림(device.py가 만든 것 포함)은 `--db data/cat_care.db`로 확인")
    return out + [""]


def db_alerts(db_path, photos):
    """DB alerts·cleanings → 기간 안 알림 목록 + 중복 검사 (밥: 10분 안 2개 / 청소: 청소 기록 없이 2개)"""
    out = []
    try:
        conn = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)   # 읽기 전용
        rows = conn.execute("SELECT type, created_at, acked_at FROM alerts ORDER BY created_at").fetchall()
        cleans = [r[0] for r in conn.execute("SELECT cleaned_at FROM cleanings ORDER BY cleaned_at")]
        conn.close()
    except sqlite3.Error as e:
        return [f"- ⚠️ DB를 못 읽음: {e}"]
    if photos:
        a, b = photos[0]["t"].isoformat(), (photos[-1]["t"] + timedelta(minutes=1)).isoformat()
        rows = [r for r in rows if a <= r[1] <= b]
    meals = [datetime.fromisoformat(r[1]) for r in rows if r[0] == "meal"]
    dup_meal = [(x, y) for x, y in zip(meals, meals[1:]) if (y - x).total_seconds() < MEAL_DUP_S]
    cl = [r[1] for r in rows if r[0] == "clean"]
    dup_clean = [(x, y) for x, y in zip(cl, cl[1:]) if not any(x < c <= y for c in cleans)]
    out += [f"- DB 알림 (기록 기간 안): {len(rows)}개 — 밥 {len(meals)}, 청소 {len(cl)}, "
            f"안 끈 것 {sum(1 for r in rows if not r[2])}",
            f"{'✅' if not dup_meal else '❌'} 밥 알림 {MEAL_DUP_S // 60}분 안에 2개: {len(dup_meal)}번",
            f"{'✅' if not dup_clean else '❌'} 청소 알림이 청소 기록 없이 2개: {len(dup_clean)}번"]
    for r in rows[:SHOW]:
        out.append(f"- {r[1]} {r[0]} → 끈 시각 {r[2] or '아직'}")
    return out


# ---------------- 실행 ----------------
def analyze(paths, db_path=None):
    photos, events = load(paths)
    visits = [v for v in (parse_visit(t, e) for t, e in events) if v]
    lines = [f"# 🐈 camera_ai 기록 분석 ({datetime.now():%Y-%m-%d %H:%M} 실행)", ""]
    lines += s_overview(photos, events, paths)
    lines += s_speed(photos)
    lines += s_visits(visits)
    litter_lines, detail = s_litter(visits, photos)
    lines += litter_lines
    lines += s_lid(visits, detail)
    lines += s_scores(photos)
    lines += s_alerts(events, photos, db_path)
    return lines


def expand(patterns):
    """윈도우 PowerShell은 * 를 안 풀어 줌 → 직접 풀기"""
    files = []
    for p in patterns:
        hit = sorted(glob.glob(p))
        files += hit if hit else [p]
    return [f for f in files if Path(f).is_file()]


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="camera_ai.py 기록 파일(CSV) 요약 — 9단계")
    ap.add_argument("csv", nargs="+", help="ai_log_<날짜>.csv (여러 개, * 가능)")
    ap.add_argument("--db", help="DB 파일 (alerts 표도 확인, 읽기만 함)")
    ap.add_argument("--md", help="결과를 이 마크다운 파일로도 저장")
    args = ap.parse_args()
    files = expand(args.csv)
    if not files:
        raise SystemExit(f"CSV 파일이 없음: {' '.join(args.csv)}")
    text = "\n".join(analyze(files, args.db))
    sys.stdout.reconfigure(encoding="utf-8")
    print(text)
    if args.md:
        Path(args.md).parent.mkdir(parents=True, exist_ok=True)
        Path(args.md).write_text(text + "\n", encoding="utf-8")
        print(f"\n💾 저장: {args.md}")
