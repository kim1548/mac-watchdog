"""맥미니 지킴이 — 켜 둬야 하는 프로그램이 꺼지면 알린다.

  python3 watchdog.py run        2분마다 본다(launchd 가 켜 둔다)
  python3 watchdog.py status     지금 켜진 것 · 꺼진 것
  python3 watchdog.py health     재부팅이 필요한지(스왑 · 파일 감시 프로세스 · 정리 안 된 프로세스 · 켜 둔 날수)
  python3 watchdog.py start      꺼져 있는 것 가운데 auto 만 켠다 — manual 은 절대 켜지 않는다

목록 = items.json. 일부러 꺼 둔 것은 mute.txt 에 이름을 한 줄씩 적으면 알리지도 켜지도 않는다.
재부팅 뒤 15분 안에 처음 돌면 start 를 한 번 하고, manual 은 꺼져 있다고 알리기만 한다.
알림은 WATCHDOG_NOTIFY_URL 로 {"text", "level"} JSON 을 POST 한다(텔레그램 등으로 넘겨 주는 중계 주소).
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
NOTIFY = os.environ.get("WATCHDOG_NOTIFY_URL", "http://127.0.0.1:8080/api/notify")
EVERY = 60
NEED = 4                # 이만큼 잇달아(약 4분) 꺼져 있어야 알린다(재시작하는 몇 초에는 안 울리게)
CPU_WINDOW = 10         # 파일 감시 프로세스의 CPU 는 최근 이만큼(분)의 평균으로 본다


def log(*a):
    print(time.strftime("%m-%d %H:%M:%S"), *a, flush=True)


def config():
    with open(os.path.join(HERE, "items.json"), encoding="utf-8") as f:
        return json.load(f)


def items():
    its = config()["items"]
    try:
        with open(os.path.join(HERE, "mute.txt"), encoding="utf-8") as f:
            mute = {x.strip() for x in f if x.strip() and not x.startswith("#")}
    except OSError:
        mute = set()
    return [i for i in its if i["name"] not in mute]


def alive(pattern):
    return subprocess.run(["/usr/bin/pgrep", "-f", pattern], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def notify(text, level="info"):
    try:
        req = urllib.request.Request(NOTIFY, json.dumps({"text": "[지킴이] " + text, "level": level}).encode(), {"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=20).read()
        return True
    except Exception as e:                               # noqa: BLE001 — 알림이 안 가도 지킴이는 계속 돈다
        log("알림 실패:", repr(e), "|", text)
        return False


def uptime():
    out = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.boottime"], stdout=subprocess.PIPE, universal_newlines=True).stdout
    try:
        return time.time() - int(out.split("sec = ")[1].split(",")[0])
    except (IndexError, ValueError):
        return 1e9


def health_rules():
    """재부팅을 권하는 기준 — items.json 의 "health". [주의, 권함] · None = 그 단계 없음"""
    return config().get("health", {})


def measure(cpu_hist):
    """맥미니 건강 지표. 바탕화면 폴더를 안 읽고 잴 수 있는 것만(자동 시작된 프로그램은 그 폴더를 못 읽는다)."""
    out = subprocess.run(["/usr/sbin/sysctl", "-n", "vm.swapusage"], stdout=subprocess.PIPE, universal_newlines=True).stdout
    try:
        swap = float(out.split("used = ")[1].split("M")[0]) / 1024
    except (IndexError, ValueError):
        swap = None
    ps = subprocess.run(["/bin/ps", "-Ao", "stat=,pcpu=,rss=,comm="], stdout=subprocess.PIPE, universal_newlines=True).stdout.splitlines()
    zomb = sum(1 for x in ps if x.split()[:1] and x.split()[0].startswith("Z"))
    fcpu = fmem = None
    for x in ps:
        p = x.split(None, 3)
        if len(p) == 4 and p[3].rstrip().endswith("/fseventsd"):
            fcpu, fmem = float(p[1]), float(p[2]) / 1048576
    if fcpu is not None:
        cpu_hist.append(fcpu)
        del cpu_hist[:-CPU_WINDOW]
    return {"swap": swap, "fse_cpu": sum(cpu_hist) / len(cpu_hist) if cpu_hist else None, "fse_mem": fmem, "zombie": zomb, "days": uptime() / 86400}


HEALTH_ROWS = [("swap", "스왑 사용량", "%.1fGB"), ("fse_cpu", "파일 감시 프로세스 CPU(10분 평균)", "%.0f%%"), ("fse_mem", "파일 감시 프로세스 메모리", "%.1fGB"),
               ("zombie", "정리 안 된 프로세스", "%d개"), ("days", "켜 둔 날수", "%.0f일")]


def judge(m, rules):
    """(판정, 표 줄들, 걸린 까닭들). 하나라도 권함 기준을 넘으면 재부팅 권함, 주의 기준만 넘으면 주의."""
    rows, why, warn = [], [], []
    for key, label, fmt in HEALTH_ROWS:
        v = m.get(key)
        lo, hi = (rules.get(key) or [None, None])[:2]
        lvl = "" if v is None else "권함" if hi is not None and v >= hi else "주의" if lo is not None and v >= lo else "정상"
        txt = fmt % v if v is not None else "-"
        rows.append([label, txt, fmt % lo if lo is not None else "-", fmt % hi if hi is not None else "-", lvl or "-"])
        if lvl == "권함":
            why.append("%s %s(기준 %s)" % (label, txt, fmt % hi))
        elif lvl == "주의":
            warn.append("%s %s" % (label, txt))
    return ("재부팅 권함" if why else "주의" if warn else "정상"), rows, why or warn


def hub_card(m, rules, down, state, gap=None):
    """대시보드 카드용 파일 + 판정이 '재부팅 권함'이 되면 하루 한 번 알림."""
    verdict, rows, why = judge(m, rules)
    load = os.getloadavg()
    summ = {"name": "맥미니 상태",
            "detail": "%s · 켠 지 %.0f일 · 부하 %.1f · 꺼진 프로그램 %d%s" % (verdict, m["days"], load[1], len(down),
                                                                " · 마지막으로 꺼져 있던 구간 " + gap_text(gap) if gap else ""),
            "table": {"head": ["지표", "지금", "주의", "재부팅 권함", "판정"], "rows": rows}}
    msgs = []
    if verdict == "재부팅 권함":
        msgs.append("재부팅 권함 — " + " · ".join(why))
    if down:
        msgs.append("꺼져 있음: " + ", ".join(down))
    if msgs:
        summ["error"] = " / ".join(msgs)
    tmp = os.path.join(HERE, "hub_status.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"ts": int(time.time() * 1000), "summary": summ}, f, ensure_ascii=False)
    os.replace(tmp, os.path.join(HERE, "hub_status.json"))
    if verdict == "재부팅 권함" and time.time() - state.get("told", 0) > 86400:
        if notify("맥미니 재부팅 권함 — " + " · ".join(why) + " (대시보드 '맥미니 상태' 카드)", "error"):
            state["told"] = time.time()
            with open(os.path.join(HERE, "health_state.json"), "w", encoding="utf-8") as f:
                json.dump(state, f)
    return verdict


def start_missing():
    """꺼져 있는 auto 만 켠다. 켜져 있는 것은 건드리지 않는다(재시작 아님)."""
    done, failed = [], []
    for it in items():
        if it["kind"] != "auto" or alive(it["pattern"]):
            continue
        log("켬:", it["name"], "←", it["start"])
        try:
            subprocess.run(["/bin/zsh", "-c", "cd ~ && " + it["start"]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
        except subprocess.TimeoutExpired:
            pass
        time.sleep(2)
        (done if alive(it["pattern"]) else failed).append(it["name"])
    return done, failed


def status():
    for it in items():
        print("%-4s %-6s %s" % ("켜짐" if alive(it["pattern"]) else "꺼짐", "수동" if it["kind"] == "manual" else "", it["name"]))


def downtime():
    """지킴이가 마지막으로 살아 있던 때부터 지금까지 3분 넘게 비었으면 (꺼진 시각, 켜진 시각). 재부팅 · 정전 동안 = 지켜보던 프로그램도 꺼져 있던 구간."""
    try:
        with open(os.path.join(HERE, "status.json"), encoding="utf-8") as f:
            last = json.load(f).get("ts", 0) / 1000
    except (OSError, ValueError):
        return None
    now = time.time()
    if not last or now - last < 180:
        return None
    with open(os.path.join(HERE, "downtime.log"), "a", encoding="utf-8") as f:
        f.write("%s ~ %s (%d분)\n" % (time.strftime("%Y-%m-%d %H:%M", time.localtime(last)), time.strftime("%Y-%m-%d %H:%M", time.localtime(now)), (now - last) / 60))
    return last, now


def gap_text(g):
    return "%s ~ %s(%d분)" % (time.strftime("%m-%d %H:%M", time.localtime(g[0])), time.strftime("%H:%M", time.localtime(g[1])), (g[1] - g[0]) / 60)


def run():
    log("지킴이 시작 · 가동 %.0f분" % (uptime() / 60))
    gap = downtime()
    if gap:
        log("꺼져 있던 구간:", gap_text(gap))
    can_start = True
    probe = config().get("probe_dir")                    # launchd 로 자동 시작된 프로그램은 바탕화면 · 문서 폴더를 읽을 권한이 없을 수 있다(맥의 개인정보 보호) — 그러면 여기서는 못 켠다
    if probe:
        try:
            log("%s 읽기 됨(%d개)" % (probe, len(os.listdir(os.path.join(HOME, probe)))))
        except OSError as e:
            log("%s 를 못 읽음 — 재부팅 뒤 자동으로 켜지는 못하고 알리기만 함:" % probe, e)
            can_start = False
    its = items()
    hello = ("지킴이 켜짐 — %d개를 1분마다 봄(수동 %d · 자동 %d)" % (len(its), sum(i["kind"] == "manual" for i in its), sum(i["kind"] == "auto" for i in its))
             + (" · 꺼져 있던 구간 %s — 그동안 지켜보던 프로그램도 멈춰 있었음" % gap_text(gap) if gap else ""))
    unsent = [] if notify(hello, "error" if gap else "info") else [hello]      # 재부팅 직후에는 알림 중계가 아직 안 떠 있다 — 뜨면 다시 보낸다
    if uptime() < 900:                                   # 방금 재부팅됨
        time.sleep(60)                                   # 알림 중계가 뜰 때까지
        done, failed = start_missing() if can_start else ([], [])
        dead = [i["name"] for i in items() if i["kind"] == "manual" and not alive(i["pattern"])]
        off = [i["name"] for i in items() if i["kind"] == "auto" and not alive(i["pattern"])]
        if not can_start:
            notify("맥미니가 다시 켜짐. 자동 항목 %d개가 꺼져 있음 — 터미널에서 `start_all.sh` 를 돌리면 한 번에 켜짐(자동으로는 권한이 없어 못 켬). %s" % (
                len(off), "수동 항목도 꺼져 있음(직접 켤 것): " + ", ".join(dead) if dead else "수동 항목은 모두 켜져 있음"), "error")
        else:
            notify("맥미니가 다시 켜짐. 켠 것 %d개%s. %s" % (
                len(done), " · 못 켠 것: " + ", ".join(failed) if failed else "",
                "수동 항목은 자동으로 켜지 않음 — 꺼져 있는 것: " + ", ".join(dead) if dead else "수동 항목은 모두 켜져 있음"), "error" if dead or failed else "info")
    miss, told, cpu_hist = {}, set(), []
    try:
        with open(os.path.join(HERE, "health_state.json"), encoding="utf-8") as f:
            hstate = json.load(f)
    except (OSError, ValueError):
        hstate = {}
    while True:
        down, back = [], []
        for it in items():
            n = it["name"]
            if alive(it["pattern"]):
                if n in told:
                    back.append(n)
                    told.discard(n)
                miss.pop(n, None)
                continue
            miss[n] = miss.get(n, 0) + 1
            if miss[n] >= NEED and n not in told:
                down.append(("수동 " if it["kind"] == "manual" else "") + n)
                told.add(n)
        if down and not notify("꺼져 있음: " + ", ".join(down) + " — auto 항목은 `start_all.sh` 로 켬", "error"):
            told.difference_update(x.replace("수동 ", "") for x in down)        # 못 알렸으면 다음에 다시
        if back:
            notify("다시 켜짐: " + ", ".join(back))
        if unsent and notify(unsent[0], "error" if gap else "info"):
            unsent.clear()
        try:
            verdict = hub_card(measure(cpu_hist), health_rules(), sorted(told), hstate, gap)
            with open(os.path.join(HERE, "status.json"), "w", encoding="utf-8") as f:
                json.dump({"ts": int(time.time() * 1000), "down": sorted(told), "health": verdict}, f, ensure_ascii=False)
        except Exception as e:                           # noqa: BLE001 — 지표를 못 재도 꺼짐 감시는 계속
            log("건강 지표 오류:", repr(e))
        time.sleep(EVERY)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "run":
        run()
    elif cmd == "start":
        d, f = start_missing()
        print("켠 것:", ", ".join(d) or "없음", "| 못 켠 것:", ", ".join(f) or "없음")
        status()
    elif cmd == "health":
        m = measure([])
        v, rows, why = judge(m, health_rules())
        print(v, "|", " · ".join(why))
        for r in rows:
            print("  %-34s %8s  주의 %8s  권함 %8s  %s" % tuple(r))
    else:
        status()
