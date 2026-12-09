# camera_ai.py — 7단계: B 메인 프로그램 (카메라 → 구역 판정 → 머문 시간)
#
# 한 바퀴 (계획서): 사진 1장 받기 → 구역마다 잘라서 YOLO26n → 고양이 위치 → 머문 시간
#   - 7-A: 입력 읽기 · 구역 판정 · 머문 시간 · 기록 파일
#   - 7-B: DB 저장 + 알림 / 7-C: snapshot.jpg / 7-D: 카메라 크기 확인·다시 시도 (나중에 붙임)
#
# 입력 (--source 하나로):
#   숫자        → 카메라 (0 = /dev/video0). 시각 = 실제 지금 시각
#   폴더        → 사진들을 이름 순서로. 시각 = 첫 장부터 INTERVAL_S초씩 (가짜 시각)
#   영상 파일   → INTERVAL_S초마다 1장 뽑기. 시각 = 시작 시각 + 영상 안의 시간
#
# 실행 예:  python camera_ai.py --source images
#           python camera_ai.py --source videos/litter1.mp4
#           python camera_ai.py --source 0
#
# 최근 사진: data/snapshot.jpg (카메라) / data/test_snapshot.jpg (사진·영상), 5초마다, 1296×972 (웹이 읽음)
# 기록 파일: data/ai_log_<날짜>.csv (사진마다 한 줄 + 방문 끝 줄, Git 제외)
#   9단계에서 영상 대신 이 파일로 화장실 끊김 허용·오인식·처리 시간을 확인
import argparse
import csv
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

import cv2

import db
import zone_check as zc
from alerts import check_clean, check_meal
from stay_tracker import StayTracker, fmt

INTERVAL_S = 1.0             # 사진 간격(초). 끊김 허용(3초)보다 짧아야 함 → 1~2초
# 끊김 허용(초): 마지막으로 본 뒤 이 시간 안에 다시 보이면 같은 방문 (계획서)
# 화장실은 뚜껑 윗구멍으로 들어가는 형태라 안에 있는 동안 안 보임 → 길게 (계획서)
# 90초: 대변 1분 내외 기준 (12-05). 9단계 기록 파일에서 litter 방문이 짧게 쪼개지면 늘림
GAP_S = {"bowl": 3.0, "litter": 90.0}
MAX_GAP_S = 3.0              # 사진 간격이 이보다 길면 경고 (계획서: 한 바퀴 3초 미만, 밥그릇 끊김 허용과 같음)
CAM_SIZE = (2592, 1944)      # 카메라에 요청할 크기 (4:3, 12-03 결정)
CAM_FOURCC = "YUYV"          # 사진 형식: 압축 없는 YUYV (12-09, 팀원 시험: 카메라 MJPEG은 블록이 보임). None = 카메라 기본
CAM_WARMUP_S = 2.0           # 켠 직후 사진은 어둡고 색이 틀림 → 이 시간 동안 받은 사진은 버림 (예열)
CAM_RETRY_S = (2, 5, 10, 30) # 끊기면 기다렸다 다시 열기(초). 잠깐 끊김은 빨리, 오래 끊기면 마지막 값(30초)마다
PHOTO_EXT = {".jpg", ".jpeg", ".png"}
LOG_DIR = zc.BASE / "data"   # 기록 파일 폴더 (DB와 같은 곳, Git 제외)
TEST_DB = LOG_DIR / "test_cat_care.db"   # 사진·영상 입력(가짜 시각)용. 진짜 DB는 db.DB_PATH
# 웹이 보여 주는 최근 사진 (7-C, C안): 판정한 사진에 구역·박스를 그려 5초마다 저장 (계획서)
SNAPSHOT = LOG_DIR / "snapshot.jpg"            # 카메라 입력 → 웹이 읽음
TEST_SNAPSHOT = LOG_DIR / "test_snapshot.jpg"  # 사진·영상 입력 (웹에 시험 장면이 섞이지 않게)
SNAPSHOT_EVERY_S = 5         # 저장 간격(초) (계획서)
SNAPSHOT_SIZE = (1296, 972)  # 보여 주기용으로 반 크기 (4:3 그대로, 판정은 원본으로 함, 12-05 결정)
SNAPSHOT_QUALITY = 90        # JPEG 품질


# ---------------- 7-A-1: 입력 읽기 ----------------
def natural_key(path):
    """home2 가 home10 보다 앞에 오도록 숫자 부분은 숫자로 비교"""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", path.name)]


class CameraError(Exception):
    """카메라를 못 열거나 사진을 못 받음 (7-D-2에서 다시 시도)"""


def fourcc_name(cap):
    """카메라가 실제로 보내는 형식 (예: YUYV, MJPG). 알 수 없으면 ?"""
    code = int(cap.get(cv2.CAP_PROP_FOURCC))
    name = "".join(chr((code >> 8 * i) & 0xFF) for i in range(4)).strip("\x00 ")
    return name if name.isprintable() and name else "?"


def is_4_3(w, h):
    return abs(w / h - 4 / 3) < 0.01


def open_camera(index):
    """7-D-1: 열기 → 크기 요청 → 첫 사진으로 실제 크기 확인 → 예열.
    돌려줌: (cap, 실제 크기, 알림 문구 목록). 4:3이 아니면 멈춤(12-05 결정 A: 구역이 어긋나 틀린 기록이 쌓임)"""
    api = cv2.CAP_V4L2 if os.name == "posix" else cv2.CAP_ANY     # 파이(리눅스)는 V4L2로 (박이솔 님 test_camera와 같은 방식)
    cap = cv2.VideoCapture(index, api)
    if not cap.isOpened():
        cap.release()
        raise CameraError(f"카메라 {index}번을 열 수 없음 — 연결 또는 다른 프로그램"
                          "(웹 '사진 찍기' 버튼·test_camera 미리보기)이 쓰는 중인지 확인")
    if CAM_FOURCC:
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*CAM_FOURCC))
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, CAM_SIZE[0])  # 요청일 뿐, 카메라가 조용히 다른 크기를 줄 수 있음
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, CAM_SIZE[1])
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)            # 쌓인 옛 사진 대신 최신 사진을 받게

    ok, img = cap.read()                           # 실제 크기는 받은 사진으로 확인
    if not ok or img is None:
        cap.release()
        raise CameraError(f"카메라 {index}번에서 첫 사진을 못 받음")
    h, w = img.shape[:2]
    fmt_got = fourcc_name(cap)                     # 형식도 요청과 다를 수 있어서 실제 값을 남김 (9단계 확인용)
    notes = [f"camera_ok {w}x{h} {fmt_got} (요청 {CAM_SIZE[0]}x{CAM_SIZE[1]} {CAM_FOURCC or '기본'})"]
    if CAM_FOURCC and fmt_got not in (CAM_FOURCC, "?"):
        notes.append(f"camera_warn 형식이 요청({CAM_FOURCC})과 다른 {fmt_got} (화질 확인 필요)")
    if not is_4_3(w, h):
        cap.release()
        raise SystemExit(f"⛔ 카메라가 {w}×{h}(4:3 아님)을 줌 → 구역이 어긋나서 멈춤. "
                         f"카메라 설정을 {CAM_SIZE[0]}×{CAM_SIZE[1]}로 맞춰야 함")
    if (w, h) != CAM_SIZE:
        notes.append(f"camera_warn 요청보다 작은 {w}x{h} (4:3이라 구역은 맞음 / 인식은 조금 약해질 수 있음)")

    t_end = time.monotonic() + CAM_WARMUP_S        # 예열: 밝기·색이 맞춰질 때까지 받은 사진은 버림
    warm = 1
    while time.monotonic() < t_end:
        if not cap.read()[0]:
            cap.release()
            raise CameraError(f"카메라 {index}번 예열 중 사진을 못 받음")
        warm += 1
    notes[0] += f" 예열 {CAM_WARMUP_S:g}초 {warm}장 버림"      # 쉼표 없이 (CSV 칸이 나뉘지 않게)
    return cap, (w, h), notes


def from_camera(index, interval):
    """카메라 사진을 interval초마다. 카메라 소식(연결·경고·끊김)은 사진 없이 (None, 시각, 문구)로 알림 → run()이 기록.
    7-D-2: 열기·사진 받기에 실패하면 꺼지지 않고 CAM_RETRY_S 간격으로 끝까지 다시 시도 (12-05 결정 A).
    다시 열었는데 4:3이 아니면 open_camera()가 멈춤 (설정 문제라 기다려도 안 고쳐짐)"""
    cap, n, tries, lost_at = None, 0, 0, None
    try:
        while True:
            if cap is None:                            # 열기 (처음, 또는 끊긴 뒤 다시)
                try:
                    cap, _, notes = open_camera(index)
                except CameraError as e:
                    wait = CAM_RETRY_S[min(tries, len(CAM_RETRY_S) - 1)]
                    tries += 1
                    lost_at = lost_at or datetime.now()
                    yield None, datetime.now(), f"camera_error {e} → {wait:g}초 뒤 다시 시도 ({tries}번째)"
                    time.sleep(wait)
                    continue
                if lost_at:
                    notes[0] += f" · 다시 연결 (끊긴 시간 {(datetime.now() - lost_at).total_seconds():.0f}초)"
                tries, lost_at = 0, None               # 다시 붙으면 기다리는 시간은 처음(2초)부터
                for note in notes:
                    yield None, datetime.now(), note

            t0 = time.monotonic()
            ok, img = cap.read()
            if not ok or img is None:                  # 잘 돌다가 끊김 → 닫고 다시 열기
                cap.release()
                cap = None
                wait = CAM_RETRY_S[0]
                tries, lost_at = 1, datetime.now()
                yield None, lost_at, f"camera_error 사진을 못 받음 → {wait:g}초 뒤 다시 시도 (1번째)"
                time.sleep(wait)
                continue
            n += 1
            yield img, datetime.now(), f"cam{n}"
            # 다음 사진까지 남은 시간만 쉼 (판정에 걸린 시간 포함해서 간격 맞추기)
            time.sleep(max(0.0, interval - (time.monotonic() - t0)))
    finally:
        if cap is not None:
            cap.release()


def from_folder(folder, interval, start):
    paths = sorted((p for p in folder.iterdir() if p.suffix.lower() in PHOTO_EXT), key=natural_key)
    if not paths:
        raise SystemExit(f"사진이 없음: {folder}")
    for i, p in enumerate(paths):
        yield zc.load_bgr(p), start + timedelta(seconds=i * interval), p.name


def from_video(path, interval, start):
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise SystemExit(f"영상을 열 수 없음: {path}")
    try:
        next_s = 0.0
        while cap.grab():                              # 한 장씩 넘기기 (풀기는 필요할 때만)
            sec = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000
            if sec + 1e-6 < next_s:
                continue
            ok, img = cap.retrieve()
            if not ok:
                break
            yield img, start + timedelta(seconds=sec), f"{path.name}@{sec:.1f}s"
            next_s += interval
    finally:
        cap.release()


def frames(source, interval=INTERVAL_S, start=None):
    """(사진 BGR, 시각, 이름)을 차례로 돌려준다."""
    start = start or datetime.now().replace(microsecond=0)
    if source.isdigit():
        return from_camera(int(source), interval)
    p = Path(source)
    if p.is_dir():
        return from_folder(p, interval, start)
    if p.is_file():
        return from_video(p, interval, start)
    raise SystemExit(f"입력을 찾을 수 없음: {source}")


# ---------------- 7-A-2: 한 바퀴 판정 ----------------
def load_model():
    """NCNN 모델 (zone_check.load_model, 없으면 변환 방법을 알려 주고 멈춤) + 준비 운동"""
    import numpy as np
    model = zc.load_model()
    # 첫 판정은 준비 시간이 붙어 느림 → 빈 사진으로 한 번 미리 돌려 둠 (첫 사진 시각이 밀리지 않게)
    model.predict(np.zeros((640, 640, 3), np.uint8), imgsz=640, verbose=False)
    return model


def judge(model, img, zones):
    """사진 1장 → (위치, 구역별 고양이 점수, 처리 시간 ms, details)
    위치 = 고양이로 인정된 구역 중 점수가 가장 높은 곳, 없으면 None (구역 밖)
    details = {구역: (구역 좌표, check_zone 결과)} → snapshot 그리기(zone_check.draw)에 그대로 씀 (7-C)"""
    t0 = time.perf_counter()
    scores, details = {}, {}
    for z, zone in zones.items():
        res = zc.check_zone(model, img, zone)          # 점수 0.4 · 가운데 점 · 강아지 비교 (2단계)
        details[z] = (zone, res)                       # 고양이·강아지 박스까지 (다시 계산하지 않음)
        if res[0] is not None:
            scores[z] = res[0]
    where = max(scores, key=scores.get) if scores else None
    return where, scores, (time.perf_counter() - t0) * 1000, details


# ---------------- 7-A-4: 기록 파일 ----------------
class DailyLog:
    """data/ai_log_<날짜>.csv 에 한 줄씩. 날짜(사진 시각 기준)가 바뀌면 새 파일.
    한 줄 쓸 때마다 바로 저장 → 파이가 갑자기 꺼져도 앞 기록은 남음. 오래된 파일은 지우지 않음"""
    # ms = 판정 시간, loop_ms = 처리 시간(판정~snapshot), gap_s = 이전 사진과의 간격 (7-D-3)
    HEADER = ["time", "source", "where", "bowl_score", "litter_score", "ms", "event", "loop_ms", "gap_s"]

    def __init__(self, folder=LOG_DIR):
        self.folder = Path(folder)
        self.day = self.f = self.w = None

    def _open(self, day):
        self.close()
        self.folder.mkdir(parents=True, exist_ok=True)
        path, k = self.folder / f"ai_log_{day}.csv", 1
        header = ",".join(self.HEADER)
        while path.exists():                           # 칸이 다른 예전 파일이면 섞지 않고 _2, _3 … 로 따로
            with open(path, encoding="utf-8") as old:
                if old.readline().strip() == header:
                    break
            k += 1
            path = self.folder / f"ai_log_{day}_{k}.csv"
        new = not path.exists()
        self.f = open(path, "a", newline="", encoding="utf-8")   # 다시 켜면 이어 씀
        self.w = csv.writer(self.f)
        if new:
            self.w.writerow(self.HEADER)
        self.day, self.path = day, path

    def row(self, now, source="", where=None, scores=None, ms=None, event="", loop_ms=None, gap_s=None):
        day = f"{now:%Y-%m-%d}"
        if day != self.day:
            self._open(day)
        scores = scores or {}
        place = (where or "out") if source else ""             # 사건 줄은 위치 칸 비움
        self.w.writerow([now.isoformat(timespec="seconds"), source, place,
                         f"{scores['bowl']:.2f}" if "bowl" in scores else "",
                         f"{scores['litter']:.2f}" if "litter" in scores else "",
                         f"{ms:.0f}" if ms is not None else "", event,
                         f"{loop_ms:.0f}" if loop_ms is not None else "",
                         f"{gap_s:.1f}" if gap_s is not None else ""])
        self.f.flush()

    def close(self):
        if self.f:
            self.f.close()
            self.f = None


# ---------------- 7-A-3: 머문 시간 연결 ----------------
NAME_KO = {"bowl": "밥그릇", "litter": "화장실", None: "구역 밖"}


def visit_event(v):
    """기록 파일 '사건' 칸: visit bowl 08:00:03~08:00:14 11s"""
    return f"visit {v['zone']} {v['entered_at']:%H:%M:%S}~{v['left_at']:%H:%M:%S} {v['duration_s']:.0f}s"


def on_visit(v, log, now, conn=None, why=""):
    """방문 1개가 끝났을 때 → DB visits에 저장 (7-B-2) + 화면·기록 파일.
    DB 저장이 실패해도 멈추지 않음: db_error를 남기고 계속 (방문 내용은 기록 파일에 남아 복구 가능)"""
    event = visit_event(v) + (" (closed)" if why else "")
    note = ""
    if conn is not None:
        try:
            if db.save_visit(conn, v):                 # stay_seconds(20초) 이상이면 counted=1 (계획서)
                event, note = event + " counted", " → 횟수 +1"
        except Exception as e:                         # 잠김(5초 넘게 기다려도 안 풀림) 등
            event = f"db_error {type(e).__name__}: {e} | {event}"
            note = f"  ⚠️ DB 저장 실패: {e}"
    print(f"   🐈 방문 끝{why}: {fmt(v)}{note}")
    log.row(now, event=event)


# ---------------- 7-B-3: 알림 연결 ----------------
ALERT_KO = {"meal": "밥 시간", "clean": "화장실 청소"}


def check_alerts(conn, log, now):
    """1초(한 바퀴)마다 밥·청소 알림 확인 → 조건이 맞으면 alerts 표에 한 줄 (5·6단계 함수, 중복 방지 포함).
    DB가 잠겨 실패해도 멈추지 않음: db_error를 남기고 다음 바퀴에 다시 확인. 돌려줌: 만든 알림 종류 목록"""
    made = []
    for kind, check in (("meal", check_meal), ("clean", check_clean)):
        try:
            if check(conn, now):
                made.append(kind)
                print(f"   🔔 알림: {ALERT_KO[kind]} ({kind})")
                log.row(now, event=f"alert {kind}")
        except Exception as e:
            print(f"   ⚠️ 알림 확인 실패 ({kind}): {e}")
            log.row(now, event=f"db_error {type(e).__name__}: {e} | check_{kind}")
    return made


# ---------------- 7-C-2: snapshot 저장 ----------------
def choose_snapshot(source):
    """카메라 → snapshot.jpg (웹이 읽음) / 사진·영상 → test_snapshot.jpg (DB 나누는 규칙과 같음)"""
    return (SNAPSHOT, "웹 화면용 — 카메라 입력") if source.isdigit() else (TEST_SNAPSHOT, "시험용 — 사진·영상 입력")


def save_snapshot(img, details, where, now, path):
    """그리기 → 시각·위치 글씨 → 1296×972로 줄이기 → 임시 파일 → os.replace로 바꿔치기 (계획서).
    웹이 반쯤 쓰인 사진을 읽지 않게 함. 돌려줌: 걸린 시간 ms"""
    t0 = time.perf_counter()
    im = zc.draw(img, details)                         # 구역·고양이 박스·강아지 박스 (계획서, 2단계 그림과 같음)
    im = cv2.resize(im, SNAPSHOT_SIZE, interpolation=cv2.INTER_AREA)   # 정확히 절반이라 빠름
    text = f"{now:%Y-%m-%d %H:%M:%S}  {where or 'out'}"
    cv2.rectangle(im, (0, 0), (430, 36), (0, 0, 0), -1)                # 글씨 바탕 (어느 장면에서도 읽히게)
    cv2.putText(im, text, (8, 26), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
    ok, buf = cv2.imencode(".jpg", im, [cv2.IMWRITE_JPEG_QUALITY, SNAPSHOT_QUALITY])
    if not ok:
        raise RuntimeError("JPEG 변환 실패")
    path = Path(path)
    tmp = path.with_name(f"{path.stem}_tmp.jpg")       # snapshot_tmp.jpg (계획서)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_bytes(buf.tobytes())
    os.replace(tmp, path)                              # 한 번에 바꿔치기 (계획서)
    return (time.perf_counter() - t0) * 1000


# ---------------- 8단계: 구역을 DB에서 읽기 ----------------
def zone_text(name, box):
    """기록용: bowl (0.22, 0.40)~(0.45, 0.56)"""
    return f"{name} ({box[0]:.2f}, {box[1]:.2f})~({box[2]:.2f}, {box[3]:.2f})"


def read_zones(conn, default):
    """웹에서 그린 구역(DB zones 표)을 읽는다 (계획서). 웹에서 아직 안 그린 구역은 기본값(default)을 씀 (12-09 결정 A).
    돌려줌: (구역 dict, 기본값을 쓴 구역 이름 목록)"""
    saved = db.get_zones(conn) if conn is not None else {}
    zones, missing = {}, []
    for name, box in default.items():                  # 판정하는 구역은 bowl·litter 두 개로 고정
        if name in saved:
            zones[name] = saved[name]
        else:
            zones[name], missing = box, missing + [name]
    return zones, missing


def update_zones(conn, default, current, missing, log, now):
    """매 바퀴: DB에서 구역을 다시 읽고, 바뀌었으면 화면·기록 파일에 남긴다.
    DB가 잠겨 못 읽으면 직전 구역 그대로 (멈추지 않음). 돌려줌: (구역, 기본값 쓴 구역 목록)"""
    try:
        zones, now_missing = read_zones(conn, default)
    except Exception as e:
        log.row(now, event=f"db_error {type(e).__name__}: {e} | read_zones (직전 구역 사용)")
        return (current or default), missing          # 처음부터 못 읽으면 기본값
    for name, box in zones.items():
        if current is None or current.get(name) != box:
            src = "기본값" if name in now_missing else "웹"
            print(f"   🗺️ 구역 ({src}): {zone_text(name, box)}")
            log.row(now, event=f"zones_{'start' if current is None else 'changed'} {zone_text(name, box)} {src}")
    if now_missing and (current is None or now_missing != missing):
        print(f"   ⚠️ 웹에서 아직 안 그린 구역: {', '.join(now_missing)} → 기본값 사용. 웹 '구역 설정'에서 그려 주세요")
        log.row(now, event=f"zones_warn 웹에서 안 그린 구역 {' '.join(now_missing)} → 기본값")
    return zones, now_missing


def run(source_frames, model, zones, gaps=GAP_S, log_dir=LOG_DIR, conn=None, snapshot=None, notes=()):
    """사진마다 판정 → 머문 시간 → 기록 파일 (+ conn이 있으면 DB 저장·알림 확인,
    snapshot 경로가 있으면 5초마다 사진 저장).
    zones: 기본 구역. conn이 있으면 매 바퀴 DB에서 웹 구역을 읽어 쓰고, 없는 구역만 기본값 (8단계).
    입력이 끝나거나 Ctrl+C로 끄면 진행 중 방문도 저장. 돌려줌: 끝난 방문 목록"""
    tracker, visits, times = StayTracker(gaps), [], []
    log, now = DailyLog(log_dir), None
    for note in notes:                                 # 켤 때 정보 (예: 쓰는 모델) → 기록 파일 맨 앞에
        log.row(datetime.now(), event=note)
    default_zones, cur_zones, missing = zones, (None if conn is not None else zones), []
    last_snap, snap_ms = None, []
    prev_now, loops, gap_list, slow_n = None, [], [], 0     # 7-D-3: 사진 간격·처리 시간
    try:
        for img, now, name in source_frames:
            if img is None:                            # 카메라 소식 (연결·경고·끊김) → 화면·기록 파일
                print(f"   {'⚠️' if 'warn' in name or 'error' in name else '📷'} {name}")
                log.row(now, event=name)
                if name.startswith("camera_"):
                    prev_now = None                    # 끊겼다 다시 연결된 뒤 첫 사진은 간격 경고에서 뺌
                if name.startswith("camera_error"):    # 끊긴 동안에도 시간은 흐름 (7-D-2)
                    for v in tracker.update(None, now):    # 사진이 없으니 '안 보임' → 끊김 허용이 지나면 방문을 제때 끝냄
                        on_visit(v, log, now, conn)
                        visits.append(v)
                    if conn is not None:
                        check_alerts(conn, log, now)   # 밥 알림(밥 시각 ~ +10분)을 놓치지 않게
                continue
            t_loop = time.perf_counter()               # 7-D-3: 처리 시간 = 판정 ~ snapshot
            gap = (now - prev_now).total_seconds() if prev_now else None   # 사진 간격 (진짜 기준, 계획서 3초)
            prev_now = now
            if conn is not None:                       # 8단계: 웹에서 바꾼 구역을 1초 안에 반영
                cur_zones, missing = update_zones(conn, default_zones, cur_zones, missing, log, now)
            where, scores, ms, details = judge(model, img, cur_zones)   # details는 snapshot 그리기에 씀
            times.append(ms)
            for v in tracker.update(where, now):
                on_visit(v, log, now, conn)
                visits.append(v)
            if conn is not None:
                check_alerts(conn, log, now)           # 방문 저장 다음에 (방금 끝난 화장실 방문까지 세고 판단)
            if snapshot and (last_snap is None or (now - last_snap).total_seconds() >= SNAPSHOT_EVERY_S):
                last_snap = now                        # 첫 바퀴는 바로 저장 → 켜자마자 웹에 사진이 뜸
                try:
                    snap_ms.append(save_snapshot(img, details, where, now, snapshot))
                except Exception as e:                 # 디스크·파일 잠금(윈도우) 등 → 멈추지 않고 다음 5초에 다시
                    print(f"   ⚠️ 사진 저장 실패: {e}")
                    log.row(now, event=f"snapshot_error {type(e).__name__}: {e}")
            loop_ms = (time.perf_counter() - t_loop) * 1000
            loops.append(loop_ms)
            if gap is not None:
                gap_list.append(gap)
            slow = gap is not None and gap > MAX_GAP_S
            slow_n += slow
            # 사진 줄은 바퀴가 끝난 뒤에 씀 (처리 시간을 알아야 해서) → 그 바퀴의 방문·알림 줄이 바로 위에 옴
            log.row(now, name, where, scores, ms, loop_ms=loop_ms, gap_s=gap)
            score_txt = " ".join(f"{z} {s:.2f}" for z, s in scores.items())
            gap_txt = f" · 간격 {gap:.1f}초" if gap is not None else ""
            warn = f"  ⚠️ 사진 간격 {gap:.1f}초 ({MAX_GAP_S:g}초 넘음 → 밥그릇 방문이 쪼개질 수 있음)" if slow else ""
            print(f"{now:%H:%M:%S}  {name:24s} {NAME_KO[where]:6s} {score_txt:22s} "
                  f"판정 {ms:4.0f} ms · 처리 {loop_ms:4.0f} ms{gap_txt}{warn}")
    except KeyboardInterrupt:
        print("\n⏹️ Ctrl+C — 종료")
    finally:
        for v in tracker.close():                       # 안에 있던 방문은 마지막으로 본 시각까지 (계획서)
            on_visit(v, log, now, conn, " (종료 시 저장)")
            visits.append(v)
        log.close()
        if times:
            print(f"판정 평균 {sum(times) / len(times):.0f} ms, 최대 {max(times):.0f} ms ({len(times)}장)")
            print(f"처리 평균 {sum(loops) / len(loops):.0f} ms, 최대 {max(loops):.0f} ms")
            if gap_list:
                print(f"사진 간격 평균 {sum(gap_list) / len(gap_list):.1f}초, 최대 {max(gap_list):.1f}초, "
                      f"{MAX_GAP_S:g}초 넘음 {slow_n}번")
            print(f"기록 파일: {log.path}")
        if snap_ms:
            print(f"사진 저장 {len(snap_ms)}번, 평균 {sum(snap_ms) / len(snap_ms):.0f} ms → {snapshot}")
    return visits


# ---------------- 7-B-1: DB 고르기 · 열기 · 닫기 ----------------
def choose_db(source, db_arg=None):
    """돌려줌: (DB 경로, 켤 때 비울지, 설명)
    카메라 → 진짜 DB / 사진·영상(가짜 시각) → 시험 DB(켤 때마다 비움) / --db → 그 경로(안 비움)"""
    if db_arg:
        return Path(db_arg), False, "직접 지정"
    if source.isdigit():
        return Path(db.DB_PATH), False, "진짜 DB — 카메라 입력"
    return TEST_DB, True, "시험용 — 사진·영상 입력, 켤 때마다 비움"


def open_db(path, fresh=False):
    """fresh=True면 파일을 지우고 새로 만든다 (시험 DB만. 진짜 DB는 절대 안 지움)"""
    path = Path(path)
    if fresh:
        if path.resolve() == Path(db.DB_PATH).resolve():
            raise SystemExit("진짜 DB는 비울 수 없음")
        for p in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):   # WAL 보조 파일도 같이
            p.unlink(missing_ok=True)
    conn = db.connect(path)
    db.init_db(conn)                                   # 표 6개 + 설정 기본값 (있으면 그대로) (계획서)
    return conn


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="고양이 돌봄 — AI 판정 (B)")
    ap.add_argument("--source", default="0", help="카메라 번호 / 사진 폴더 / 영상 파일")
    ap.add_argument("--interval", type=float, default=INTERVAL_S, help="사진 간격(초)")
    ap.add_argument("--db", help="DB 파일 경로 (안 적으면 입력에 따라 자동)")
    args = ap.parse_args()

    db_path, fresh, why = choose_db(args.source, args.db)
    print(f"📁 DB: {db_path} ({why})")
    snap_path, snap_why = choose_snapshot(args.source)
    print(f"🖼️ 사진: {snap_path} ({snap_why}, {SNAPSHOT_EVERY_S}초마다)")
    model = load_model()                               # NCNN이 없으면 여기서 변환 방법을 알려 주고 멈춤
    print(f"🤖 모델: {zc.MODEL_NCNN.name} (NCNN)")
    conn = open_db(db_path, fresh)
    try:
        zones = zc.ZONES                               # 기본 구역. 실제로는 run()이 매 바퀴 DB(웹에서 그린 구역)를 읽음 (계획서)
        run(frames(args.source, args.interval), model, zones,
            conn=conn, snapshot=snap_path,             # 방문 저장은 run 안에서 끝냄
            notes=[f"model {zc.MODEL_NCNN.name} (NCNN)"])
    finally:
        conn.close()                                   # 진행 중 방문을 저장한 다음에 닫음
