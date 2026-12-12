# test_servo.py — 서보가 움직이는지 확인
#
# 빵판 수정본 핀
#   좌우(팬) GPIO12, 물리 핀 32
#   상하(틸트) GPIO13, 물리 핀 33
#
# gpiozero Servo 는 이 파이에서 펄스 폭을 정수 %로 잘라 1.5ms 가 1.4ms 가 된다.
# 그래서 lgpio.tx_servo 로 마이크로초를 그대로 보낸다.
#
# 기본은 좌우, 상하, 레이저 순서로 확인한다. 동시에 두 서보를 돌리지는 않는다.
#
#   python3 hw_tools/test_servo.py           좌우, 상하, 레이저
#   python3 hw_tools/test_servo.py pan       좌우만
#   python3 hw_tools/test_servo.py tilt      상하만
#   python3 hw_tools/test_servo.py laser     레이저만 잠깐 켜고 끄기
import argparse
import time

import lgpio

SERVOS = {
    "pan": (12, "좌우"),
    "tilt": (13, "상하"),
}
LASER_PIN = 22

# SG90 이 확실히 다르게 가는 폭. 기계 끝(500·2500)까지는 가지 않는다.
PAN_SWEEP = (
    (1500, "가운데"),
    (1000, "한쪽"),
    (2000, "반대쪽"),
    (1500, "가운데"),
)
# 상하는 펄스를 낮출수록 위다. 1500 은 바닥, 1200 도 아직 바닥이라 가운데를 700 으로 둔다.
TILT_SWEEP = (
    (700, "가운데"),
    (1100, "아래"),
    (600, "위"),
    (700, "가운데"),
)


class ServoLine:
    def __init__(self, pin):
        self.pin = pin
        self.handle = lgpio.gpiochip_open(0)
        rc = lgpio.gpio_claim_output(self.handle, pin, 0)
        if rc < 0:
            lgpio.gpiochip_close(self.handle)
            raise SystemExit(f"GPIO{pin} 을 열지 못했습니다 ({rc}).")

    def pulse(self, micros):
        rc = lgpio.tx_servo(self.handle, self.pin, int(micros), 50)
        if rc < 0:
            raise SystemExit(f"GPIO{self.pin} 펄스 실패 ({rc}).")

    def close(self):
        lgpio.tx_servo(self.handle, self.pin, 0, 50)
        lgpio.gpio_write(self.handle, self.pin, 0)
        lgpio.gpio_free(self.handle, self.pin)
        lgpio.gpiochip_close(self.handle)


def move(name, pin, sweep):
    print(f"\n지금 {name} 입니다. GPIO{pin}, 물리 핀 {32 if pin == 12 else 33}")
    line = ServoLine(pin)
    try:
        for micros, label in sweep:
            print(f"  {label} ({micros}µs)")
            line.pulse(micros)
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\n중간에 멈춥니다.")
        line.close()
        raise
    line.close()
    print(f"{name} 신호를 끊었습니다.")


def flash_laser():
    """GPIO22 를 잠깐 켜서 레이저가 들어오는지 본다. 끝나면 끈다."""
    print("\n레이저를 5초 동안 켭니다. 바닥을 보세요. 황동 통 속은 보지 마세요.")
    handle = lgpio.gpiochip_open(0)
    rc = lgpio.gpio_claim_output(handle, LASER_PIN, 0)
    if rc < 0:
        lgpio.gpiochip_close(handle)
        raise SystemExit(f"GPIO{LASER_PIN} 을 열지 못했습니다 ({rc}).")
    try:
        lgpio.gpio_write(handle, LASER_PIN, 1)
        time.sleep(5.0)
    finally:
        lgpio.gpio_write(handle, LASER_PIN, 0)
        lgpio.gpio_free(handle, LASER_PIN)
        lgpio.gpiochip_close(handle)
    print("레이저를 껐습니다.")


def main():
    parser = argparse.ArgumentParser(description="서보 동작 확인")
    parser.add_argument("which", nargs="?", choices=("pan", "tilt", "both", "laser"), default="both")
    args = parser.parse_args()
    if args.which == "laser":
        try:
            flash_laser()
        except KeyboardInterrupt:
            print("\n종료합니다.")
        return
    order = ("pan", "tilt") if args.which == "both" else (args.which,)
    sweeps = {"pan": PAN_SWEEP, "tilt": TILT_SWEEP}
    print("한 번에 하나만 움직입니다. 멈추려면 Ctrl+C")
    print("2초 뒤에 시작합니다.")
    try:
        time.sleep(2)
        for key in order:
            pin, name = SERVOS[key]
            move(name, pin, sweeps[key])
        if args.which == "both":
            flash_laser()
    except KeyboardInterrupt:
        print("\n종료합니다.")
        return
    print("\n확인을 마쳤습니다. 레이저는 꺼 두었습니다.")


if __name__ == "__main__":
    main()
