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
import argparse
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

import cv2

import zone_check as zc
from stay_tracker import StayTracker, fmt

INTERVAL_S = 1.0             # 사진 간격(초). 끊김 허용(3초)보다 짧아야 함 → 1~2초
# 끊김 허용(초): 마지막으로 본 뒤 이 시간 안에 다시 보이면 같은 방문 (계획서)
# 화장실은 뚜껑이 닫혀 있어 안에 들어가면 안 보임 → 길게 (계획서). 10초는 임시값, 영상·9단계 기록 보고 조정
GAP_S = {"bowl": 3.0, "litter": 10.0}
CAM_SIZE = (2592, 1944)      # 카메라에 요청할 크기 (4:3, 12-03 결정)
PHOTO_EXT = {".jpg", ".jpeg", ".png"}


# ---------------- 7-A-1: 입력 읽기 ----------------
def natural_key(path):
    """home2 가 home10 보다 앞에 오도록 숫자 부분은 숫자로 비교"""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", path.name)]


def from_camera(index, interval):
    cap = cv2.VideoCapture(index)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, CAM_SIZE[0])
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, CAM_SIZE[1])
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)            # 쌓인 옛 사진 대신 최신 사진을 받게
    if not cap.isOpened():
        raise SystemExit(f"카메라 {index}번을 열 수 없음 (다른 프로그램이 쓰는 중인지 확인)")
    try:
        n = 0
        while True:
            t0 = time.monotonic()
            ok, img = cap.read()
            if not ok:
                raise SystemExit("카메라에서 사진을 못 받음")   # 다시 시도는 7-D
            n += 1
            yield img, datetime.now(), f"cam{n}"
            # 다음 사진까지 남은 시간만 쉼 (판정에 걸린 시간 포함해서 간격 맞추기)
            time.sleep(max(0.0, interval - (time.monotonic() - t0)))
    finally:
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
    import numpy as np
    from ultralytics import YOLO
    model = YOLO(str(zc.BASE / f"{zc.MODEL}.pt"))
    # 첫 판정은 준비 시간이 붙어 느림 → 빈 사진으로 한 번 미리 돌려 둠 (첫 사진 시각이 밀리지 않게)
    model.predict(np.zeros((640, 640, 3), np.uint8), imgsz=640, verbose=False)
    return model


def judge(model, img, zones):
    """사진 1장 → (위치, 구역별 고양이 점수, 처리 시간 ms)
    위치 = 고양이로 인정된 구역 중 점수가 가장 높은 곳, 없으면 None (구역 밖)"""
    t0 = time.perf_counter()
    scores = {}
    for z, zone in zones.items():
        found = zc.check_zone(model, img, zone)[0]     # 점수 0.4 · 가운데 점 · 강아지 비교 (2단계)
        if found is not None:
            scores[z] = found
    where = max(scores, key=scores.get) if scores else None
    return where, scores, (time.perf_counter() - t0) * 1000


# ---------------- 7-A-3: 머문 시간 연결 ----------------
NAME_KO = {"bowl": "밥그릇", "litter": "화장실", None: "구역 밖"}


def on_visit(v, why=""):
    """방문 1개가 끝났을 때. 7-B에서 여기서 DB save_visit()을 부름"""
    print(f"   🐈 방문 끝{why}: {fmt(v)}")


def run(source_frames, model, zones, gaps=GAP_S):
    """사진마다 판정 → 머문 시간. 입력이 끝나거나 Ctrl+C로 끄면 진행 중 방문도 저장.
    돌려줌: 끝난 방문 목록"""
    tracker, visits, times = StayTracker(gaps), [], []
    try:
        for img, now, name in source_frames:
            where, scores, ms = judge(model, img, zones)
            times.append(ms)
            score_txt = " ".join(f"{z} {s:.2f}" for z, s in scores.items())
            warn = "  ⚠️ 3초 넘음" if ms > 3000 else ""
            print(f"{now:%H:%M:%S}  {name:24s} {NAME_KO[where]:6s} {score_txt:22s} {ms:5.0f} ms{warn}")
            for v in tracker.update(where, now):
                on_visit(v)
                visits.append(v)
    except KeyboardInterrupt:
        print("\n⏹️ Ctrl+C — 종료")
    finally:
        for v in tracker.close():                       # 안에 있던 방문은 마지막으로 본 시각까지 (계획서)
            on_visit(v, " (종료 시 저장)")
            visits.append(v)
        if times:
            print(f"한 바퀴 판정 평균 {sum(times) / len(times):.0f} ms, 최대 {max(times):.0f} ms ({len(times)}장)")
    return visits


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="고양이 돌봄 — AI 판정 (B)")
    ap.add_argument("--source", default="0", help="카메라 번호 / 사진 폴더 / 영상 파일")
    ap.add_argument("--interval", type=float, default=INTERVAL_S, help="사진 간격(초)")
    args = ap.parse_args()

    zones = zc.ZONES                                   # 8단계부터 DB zones 표에서 읽음 (계획서)
    run(frames(args.source, args.interval), load_model(), zones)
