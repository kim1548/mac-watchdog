#!/bin/zsh
# 맥미니를 다시 켠 뒤: 꺼져 있는 auto 항목을 한 번에 켠다. 켜져 있는 것은 건드리지 않는다.
# manual 항목은 켜지 않는다 — 상태를 직접 확인한 뒤 손으로 켤 것.
exec /usr/bin/python3 "$(dirname "$0")/watchdog.py" start
