# device.py — A: OLED·LED 알림, 스위치로 끄기, 레이저 놀이
#
# 알림 줄은 alerts.py 가 alerts 표에 넣는다. 이 파일은 그 줄을 보여주고 끈다.
#   - acked_at 이 비어 있으면 아직 안 끈 알림 → OLED 문구 + LED 깜빡임
#   - 스위치를 짧게 누르면 acked_at 에 끈 시각 (db.iso 형식)
#   - type 이 clean 이면 cleanings 에도 한 줄 (cleaned_at = 끈 시각)
#
# 레이저 놀이
#   - 알림이 없을 때 스위치를 길게 누르면 시작. 놀이 중 누르면 바로 정지
#   - play_time 에 하루에 한 번 자동 시작. play_minutes 가 지나면 자동 종료
#   - 끝날 때 레이저를 끄고 play_sessions 에 시작·종료 시각과 이유를 남긴다
#   - 상하는 520~770µs. 펄스가 더 낮으면 위쪽이고, 500 아래는 서보 끝이라 쓰지 않는다
#
# 핀은 빵판 기준 (README 5-3 과 같음)
#   LED GPIO17 (물리 11), 스위치 GPIO27 (물리 13), OLED I2C 0x3C
#   좌우 GPIO12 (물리 32), 상하 GPIO13 (물리 33), 레이저 GPIO22 (물리 15)
#
#   python3 device.py                 평소 화면. 밥 시간·청소 조건이면 알림
#   python3 device.py --demo meal     밥 알림을 한 줄 넣고 시험
#   python3 device.py --demo clean    청소 알림을 한 줄 넣고 시험
#                                     (끄면 청소 기록이 생겨 화장실 횟수가 0부터)
#   python3 device.py --check         OLED·LED·스위치만 확인하고 종료


import argparse
import queue
import random
import time
from datetime import datetime
from pathlib import Path

import lgpio
import smbus
from gpiozero import Button, LED
from PIL import Image, ImageDraw, ImageFont

from alerts import check_clean, check_meal
from db import _write, connect, count_litter, count_meals, get_setting, init_db, iso



PIN_LED = 17
PIN_BUTTON = 27
PIN_PAN = 12
PIN_TILT = 13
PIN_LASER = 22
OLED_ADDR = 0x3C

# 좌우는 확인된 양쪽 끝. 상하는 펄스를 낮출수록 위다.
PAN_MIN, PAN_MAX = 1000, 2000
TILT_FAR, TILT_NEAR = 520, 770
PAN_HOME = 1500
TILT_HOME = 640
OLED_WIDTH = 128
OLED_HEIGHT = 64

FONT_CANDIDATES = [
    Path("/usr/share/fonts/truetype/nanum/NanumGothic.ttf"),
    Path.home() / ".local/share/fonts/NanumGothic.ttf",
    Path(__file__).resolve().parent / "fonts" / "NanumGothic.ttf",
]

# SSD1306 128x64. 전하 펌프를 켜야 파이 3.3V 만으로 화면이 나온다.
_INIT = (
    0xAE,
    0xD5, 0x80,
    0xA8, 0x3F,
    0xD3, 0x00,
    0x40,
    0x8D, 0x14,
    0x20, 0x02,
    0xA0,             # 좌우 반전 없음. A1 이면 이 모듈에서 글자가 뒤집힌다
    0xC0,             # 위아래 반전 없음. C8 이면 180도 뒤집힌다
    0xDA, 0x12,
    0x81, 0xCF,
    0xD9, 0xF1,
    0xDB, 0x40,
    0xA4,
    0xA6,
    0x2E,
    0xAF,
)


class SSD1306:
    """adafruit 라이브러리 없이 I2C 로 128x64 OLED 에 그린다."""

    def __init__(self, bus_n=1, addr=OLED_ADDR):
        try:
            self.bus = smbus.SMBus(bus_n)
        except FileNotFoundError as exc:
            raise SystemExit("I2C 가 꺼져 있습니다. sudo raspi-config 에서 I2C 를 켜세요.") from exc
        self.addr = addr
        try:
            for value in _INIT:
                self.command(value)
        except OSError as exc:
            raise SystemExit(
                f"OLED(0x{addr:02x})에 쓰지 못했습니다. 핀 1·3·5·GND 연결을 확인하세요."
            ) from exc
        self.clear()

    def command(self, value):
        self.bus.write_byte_data(self.addr, 0x00, value)

    def clear(self):
        blank = Image.new("1", (OLED_WIDTH, OLED_HEIGHT), 0)
        self.show(blank)

    def show(self, image):
        pages = _pack(image)
        for page in range(8):
            self.command(0xB0 | page)
            self.command(0x00)
            self.command(0x10)
            chunk = pages[page * OLED_WIDTH:(page + 1) * OLED_WIDTH]
            for offset in range(0, OLED_WIDTH, 16):
                self.bus.write_i2c_block_data(self.addr, 0x40, list(chunk[offset:offset + 16]))

    def close(self):
        try:
            self.clear()
            self.command(0xAE)
        except OSError:
            pass
        self.bus.close()


def _pack(image):
    """Pillow 이미지를 SSD1306 페이지 버퍼(가로 128, 세로 8비트)로 바꾼다."""
    img = image.convert("1")
    packed = img.tobytes()
    stride = OLED_WIDTH // 8
    buf = bytearray(OLED_WIDTH * (OLED_HEIGHT // 8))
    for y in range(OLED_HEIGHT):
        row = packed[y * stride:(y + 1) * stride]
        for x in range(OLED_WIDTH):
            if row[x // 8] & (0x80 >> (x % 8)):
                buf[(y // 8) * OLED_WIDTH + x] |= 1 << (y % 8)
    return buf


_fonts = {}
_font_warned = False


def load_font(size):
    global _font_warned
    if size in _fonts:
        return _fonts[size]
    for path in FONT_CANDIDATES:
        if path.is_file():
            font = ImageFont.truetype(str(path), size)
            _fonts[size] = font
            return font
    if not _font_warned:
        print("한글 글꼴이 없습니다.  sudo apt install fonts-nanum")
        _font_warned = True
    font = ImageFont.load_default()
    _fonts[size] = font
    return font


def _clamp(value, low, high):
    return max(low, min(high, value))


def _toward(current, target, step):
    if current < target:
        return min(target, current + step)
    if current > target:
        return max(target, current - step)
    return current


class LaserRig:
    """좌우·상하 서보와 레이저. 레이저는 GPIO22 가 HIGH 일 때 켜진다."""

    def __init__(self):
        self.handle = lgpio.gpiochip_open(0)
        self.pan = PAN_HOME
        self.tilt = TILT_HOME
        self.pause_until = 0.0
        self.target = None
        self._claimed = []
        try:
            for pin in (PIN_PAN, PIN_TILT, PIN_LASER):
                rc = lgpio.gpio_claim_output(self.handle, pin, 0)
                if rc < 0:
                    raise SystemExit(f"GPIO{pin} 을 열지 못했습니다 ({rc}).")
                self._claimed.append(pin)
        except BaseException:
            self.close()
            raise

    def center(self):
        self.pan = PAN_HOME
        self.tilt = TILT_HOME
        self._send()

    def aim(self):
        """놀이 범위 안에서 한 점으로 조금씩 옮긴다. 도착하면 잠깐 멈춘 뒤 다른 점을 고른다."""
        now = time.monotonic()
        if now < self.pause_until:
            self._send()
            return
        target = self.target
        if target is None or (abs(self.pan - target[0]) <= 25 and abs(self.tilt - target[1]) <= 20):
            self.target = (
                random.randint(PAN_MIN, PAN_MAX),
                random.randint(TILT_FAR, TILT_NEAR),
            )
            self.pause_until = now + random.uniform(0.4, 1.4)
            self._send()
            return
        self.pan = _toward(self.pan, target[0], random.randint(25, 55))
        self.tilt = _toward(self.tilt, target[1], random.randint(12, 28))
        self._send()

    def laser(self, on):
        lgpio.gpio_write(self.handle, PIN_LASER, 1 if on else 0)

    def _send(self):
        self.pan = _clamp(self.pan, PAN_MIN, PAN_MAX)
        self.tilt = _clamp(self.tilt, TILT_FAR, TILT_NEAR)
        lgpio.tx_servo(self.handle, PIN_PAN, int(self.pan), 50)
        lgpio.tx_servo(self.handle, PIN_TILT, int(self.tilt), 50)

    def rest(self):
        """펄스를 끊는다. 레이저는 끈다."""
        if self.handle is None:
            return
        if PIN_LASER in self._claimed:
            self.laser(False)
        if PIN_PAN in self._claimed:
            lgpio.tx_servo(self.handle, PIN_PAN, 0, 50)
        if PIN_TILT in self._claimed:
            lgpio.tx_servo(self.handle, PIN_TILT, 0, 50)

    def _release(self, pins):
        if self.handle is None:
            return
        for pin in pins:
            try:
                lgpio.gpio_write(self.handle, pin, 0)
                lgpio.gpio_free(self.handle, pin)
            except lgpio.error:
                pass
        lgpio.gpiochip_close(self.handle)
        self.handle = None

    def close(self):
        if self.handle is None:
            return
        try:
            self.rest()
        except lgpio.error:
            pass
        self._release(self._claimed)


def play_clock(conn):
    """설정 play_time. '14:00' 이 아니면 None."""
    text = str(get_setting(conn, "play_time") or "")
    parts = text.split(":")
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        return None
    hour, minute = int(parts[0]), int(parts[1])
    if hour > 23 or minute > 59:
        return None
    return f"{hour:02d}:{minute:02d}"


def play_minutes(conn):
    try:
        minutes = int(str(get_setting(conn, "play_minutes")).strip())
    except (TypeError, ValueError):
        minutes = 5
    return _clamp(minutes, 1, 180)


def unacked(conn):
    rows = conn.execute(
        "SELECT id, type, created_at FROM alerts WHERE acked_at IS NULL ORDER BY created_at"
    ).fetchall()
    return [dict(row) for row in rows]


def ack_oldest(conn):
    """안 끈 알림 중 가장 오래된 것을 끈다. clean 이면 청소 기록도 남긴다."""
    row = conn.execute(
        "SELECT id, type FROM alerts WHERE acked_at IS NULL ORDER BY created_at, id LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    when = iso(datetime.now())
    try:
        conn.execute(
            "UPDATE alerts SET acked_at = ? WHERE id = ? AND acked_at IS NULL",
            (when, row["id"]),
        )
        if row["type"] == "clean":
            conn.execute("INSERT INTO cleanings (cleaned_at) VALUES (?)", (when,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    print(f"알림을 껐습니다. type={row['type']} acked_at={when}")
    return row["type"]


def render(conn, alerts, now, play_left):
    image = Image.new("1", (OLED_WIDTH, OLED_HEIGHT), 0)
    draw = ImageDraw.Draw(image)
    title = load_font(18)
    body = load_font(14)
    if alerts:
        kind = alerts[0]["type"]
        draw.text((2, 4), "화장실 청소" if kind == "clean" else "밥 시간!", font=title, fill=1)
        draw.text((2, 30), "눌러서 확인", font=body, fill=1)
        if len(alerts) > 1:
            draw.text((2, 48), f"알림 {len(alerts)}개", font=body, fill=1)
    elif play_left is not None:
        mins, secs = divmod(play_left, 60)
        draw.text((2, 8), "놀이 중", font=title, fill=1)
        draw.text((2, 36), f"{mins:02d}:{secs:02d}", font=title, fill=1)
    else:
        draw.text((2, 2), now.strftime("%H:%M:%S"), font=title, fill=1)
        draw.text((2, 26), f"밥 {count_meals(conn)}회", font=body, fill=1)
        draw.text((2, 46), f"화장실 {count_litter(conn)}회", font=body, fill=1)
    return image


def hardware_check():
    """OLED 에 한 줄을 그리고 LED 를 두 번 깜빡인 뒤 스위치 상태를 출력한다."""
    oled = SSD1306()
    led = LED(PIN_LED)
    button = Button(PIN_BUTTON, pull_up=True, bounce_time=0.05)
    try:
        image = Image.new("1", (OLED_WIDTH, OLED_HEIGHT), 0)
        draw = ImageDraw.Draw(image)
        font = load_font(16)
        draw.text((2, 8), "OLED 확인", font=font, fill=1)
        draw.text((2, 36), datetime.now().strftime("%H:%M:%S"), font=font, fill=1)
        oled.show(image)
        led.on()
        time.sleep(0.3)
        led.off()
        time.sleep(0.2)
        led.on()
        time.sleep(0.3)
        led.off()
        state = "눌림" if button.is_pressed else "떼짐"
        print(f"OLED에 'OLED 확인'을 보냈습니다. LED가 두 번 깜빡여야 합니다. 스위치는 지금 {state}입니다.")
        if button.is_pressed:
            print("스위치가 계속 눌린 것으로 보입니다. 버튼을 90도 돌려 꽂아 보세요.")
        time.sleep(3)
    finally:
        led.off()
        button.close()
        led.close()
        oled.close()


def run(demo=None):
    conn = connect()
    init_db(conn)
    if demo:
        _write(conn, "INSERT INTO alerts (type, created_at) VALUES (?, ?)", (demo, iso(datetime.now())))
        print(f"시험 알림을 넣었습니다. type={demo}")
        if demo == "clean":
            print("이 알림을 스위치로 끄면 cleanings 에 청소 시각이 기록됩니다.")

    oled = SSD1306()
    led = LED(PIN_LED)
    button = Button(PIN_BUTTON, pull_up=True, bounce_time=0.05, hold_time=1)
    events = queue.Queue()
    held = {"value": False}

    def on_held():
        held["value"] = True
        events.put("long")

    def on_released():
        if held["value"]:
            held["value"] = False
            return
        events.put("short")

    button.when_held = on_held
    button.when_released = on_released

    rig = None
    playing = False
    play_until = 0.0
    session_id = None
    auto_stamp = ""
    blinking = False
    last_check = 0.0

    def begin_play():
        nonlocal playing, play_until, session_id
        rig.center()
        rig.target = None
        rig.pause_until = 0.0
        rig.laser(True)
        playing = True
        play_until = time.monotonic() + play_minutes(conn) * 60
        session_id = None
        try:
            session_id = _write(
                conn,
                "INSERT INTO play_sessions (started_at) VALUES (?)",
                (iso(datetime.now()),),
            )
        except Exception:
            print("놀이 시작 기록을 저장하지 못했습니다. 놀이는 계속합니다.")
        print("레이저 놀이를 시작합니다. 황동 통 속은 보지 마세요.")

    def finish_play(reason):
        nonlocal playing, session_id
        rig.rest()
        playing = False
        saved = session_id
        session_id = None
        if saved is not None:
            try:
                _write(
                    conn,
                    "UPDATE play_sessions SET ended_at = ?, end_reason = ? WHERE id = ?",
                    (iso(datetime.now()), reason, saved),
                )
            except Exception:
                print("놀이 종료 기록을 저장하지 못했습니다.")
        print(f"레이저를 껐습니다. 이유={reason}")

    print("알림 화면을 시작했습니다. 끝내려면 Ctrl+C")
    try:
        rig = LaserRig()
        while True:
            now = datetime.now()
            if time.monotonic() - last_check >= 1:
                check_meal(conn, now)
                check_clean(conn, now)
                last_check = time.monotonic()
            while not events.empty():
                kind = events.get()
                if kind == "short":
                    if playing:
                        finish_play("switch")
                    ack_oldest(conn)
                elif kind == "long":
                    if playing:
                        finish_play("switch")
                    elif not unacked(conn):
                        begin_play()
            alerts = unacked(conn)
            if playing and alerts:
                finish_play("alert")
            elif playing and time.monotonic() >= play_until:
                finish_play("timeout")
            elif (
                not playing
                and not alerts
                and play_clock(conn) == now.strftime("%H:%M")
                and auto_stamp != now.strftime("%Y-%m-%d %H:%M")
            ):
                auto_stamp = now.strftime("%Y-%m-%d %H:%M")
                begin_play()
            elif playing:
                rig.aim()
            if alerts and not blinking:
                led.blink(on_time=0.5, off_time=0.5)
                blinking = True
            elif not alerts and blinking:
                led.off()
                blinking = False
            left = max(0, int(play_until - time.monotonic())) if playing else None
            oled.show(render(conn, alerts, now, left))
            time.sleep(0.2)
    except KeyboardInterrupt:
        print("\n종료합니다.")
    finally:
        try:
            if playing and rig is not None:
                finish_play("error")
        finally:
            if rig is not None:
                rig.close()
            led.off()
            button.close()
            led.close()
            oled.close()
            conn.close()


def main():
    parser = argparse.ArgumentParser(description="OLED·LED 알림")
    parser.add_argument("--demo", choices=("meal", "clean"), help="시험용 알림을 하나 넣고 실행")
    parser.add_argument("--check", action="store_true", help="OLED, LED, 스위치만 확인하고 종료")
    args = parser.parse_args()
    if args.check:
        hardware_check()
    else:
        run(args.demo)


if __name__ == "__main__":
    main()
