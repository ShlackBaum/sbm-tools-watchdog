"""Сторож сервера sbm-tools (оператор 29.11.2026): Aeza перезагрузила узел, а машина не включилась сама — 11,5 ч простоя.

Раз в 5 минут (GitHub Actions) проверяет сайт задачника. Сервер не отвечает (нет соединения или таймаут, а не код ошибки) дважды
с паузой 2 минуты — через API Aeza: «resume» (включить); через 4 минуты всё ещё молчит — «reboot» (force). Каждый шаг — сообщение
оператору в Telegram. Ответ 5xx — сервер жив, упало приложение: машину не трогаем, только сообщаем.
Состояние между запусками (когда действовали, когда писали) — state.json через кэш Actions: без повторных действий и спама.

Секреты (только в настройках репозитория): AEZA_API_KEY, AEZA_SERVICE_ID, TG_TOKEN, TG_CHATS (через запятую).
DRY_RUN=1 — ничего не включать и не перезагружать, только проверить и написать (проверка установки).
"""
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

URL = "https://prahov.ru/tasks/login"
HOST = "77.73.131.2"
AEZA = "https://my.aeza.net/api"
TZ = timezone(timedelta(hours=4))   # Ереван
STATE = "state.json"
DRY = os.environ.get("DRY_RUN") == "1"
ACT_COOLDOWN = 15 * 60     # после действия — дать машине подняться, не дёргать снова
NOTIFY_EVERY = 30 * 60     # про «всё ещё лежит» — не чаще раза в 30 минут


def now():
    return datetime.now(TZ)


def log(msg):
    print(f"{now():%Y-%m-%d %H:%M:%S%z} {msg}", flush=True)


def probe() -> str:
    """up — отвечает; app — машина жива, приложение отдаёт 5xx; down — нет соединения/таймаут."""
    try:
        with urllib.request.urlopen(urllib.request.Request(URL, headers={"User-Agent": "sbm-watchdog"}), timeout=20) as r:
            return "up" if r.status < 500 else "app"
    except urllib.error.HTTPError as e:
        return "up" if e.code < 500 else "app"
    except Exception as e:  # noqa: BLE001
        log(f"сайт: {e}")
    try:   # сайт молчит — а сама машина? (SSH-порт)
        with socket.create_connection((HOST, 22), timeout=10):
            return "app"
    except Exception:  # noqa: BLE001
        return "down"


def aeza(path, body=None):
    req = urllib.request.Request(AEZA + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"X-API-KEY": os.environ["AEZA_API_KEY"], "Content-Type": "application/json",
                                          "User-Agent": "sbm-watchdog"}, method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or b"{}")


def service():
    d = aeza(f"/services/{os.environ['AEZA_SERVICE_ID']}")
    it = d.get("data", d)
    if isinstance(it, dict) and "items" in it:
        it = it["items"][0]
    return it


def ctl(action):
    if DRY:
        log(f"DRY_RUN: команда «{action}» не отправлена")
        return "не отправлено (проверка)"
    r = aeza(f"/services/{os.environ['AEZA_SERVICE_ID']}/ctl", {"action": action, "force": action == "reboot"})
    log(f"Aeza ctl {action}: {json.dumps(r, ensure_ascii=False)[:300]}")
    return "отправлено"


def tg(text):
    for chat in [c.strip() for c in os.environ.get("TG_CHATS", "").split(",") if c.strip()]:
        try:
            body = json.dumps({"chat_id": chat, "text": text}).encode()
            urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{os.environ['TG_TOKEN']}/sendMessage",
                                                          data=body, headers={"Content-Type": "application/json"}), timeout=20)
        except Exception as e:  # noqa: BLE001
            log(f"Telegram {chat}: {e}")


def load():
    try:
        return json.load(open(STATE))
    except Exception:  # noqa: BLE001
        return {}


def save(st):
    json.dump(st, open(STATE, "w"))


def ago(st, k):
    return time.time() - st.get(k, 0)


def main():
    st = load()
    first = probe()
    log(f"проверка: {first}{' (DRY_RUN)' if DRY else ''}")
    if DRY:
        it = service()
        tg(f"🛡 Сторож sbm-tools: проверка установки. Сайт: {first}. Aeza видит сервер «{it.get('name')}», "
           f"статус «{it.get('status')}», задача у Aeza: {it.get('currentTask') or 'нет'}. Команды не отправлялись.")
    if first == "up":
        if st.get("down_since"):
            mins = int((time.time() - st["down_since"]) // 60)
            tg(f"✅ sbm-tools снова отвечает (не отвечал ~{mins} мин).")
        save({})
        return
    if first == "app":
        if ago(st, "notified") > NOTIFY_EVERY:
            tg("⚠️ sbm-tools: машина жива, но задачник не отвечает (ошибка 5xx или сайт молчит при живом SSH). "
               "Машину не трогаю — нужна проверка служб.")
            st["notified"] = time.time()
        save(st)
        return
    time.sleep(120)
    if probe() != "down":
        log("второй проверкой ожил — ничего не делаю")
        save(st)
        return
    st.setdefault("down_since", time.time() - 120)
    if ago(st, "acted") < ACT_COOLDOWN:
        log("недавно уже действовал — жду")
        save(st)
        return
    try:
        it = service()
    except Exception as e:  # noqa: BLE001
        tg(f"🔴 sbm-tools не отвечает, и API Aeza недоступен: {e}. Нужна ручная проверка в панели.")
        st["notified"] = st["acted"] = time.time()
        save(st)
        return
    if it.get("currentTask"):
        log(f"у Aeza идёт задача: {it.get('currentTask')}")
        if ago(st, "notified") > NOTIFY_EVERY:
            tg(f"🔴 sbm-tools не отвечает; у Aeza идёт задача по серверу ({it.get('currentTask')}) — жду её окончания.")
            st["notified"] = time.time()
        save(st)
        return
    r = ctl("resume")
    tg(f"🔴 sbm-tools не отвечает 2+ минуты. Команда включения (resume) {r}. Проверю через 4 минуты.")
    st["acted"] = st["notified"] = time.time()
    save(st)
    time.sleep(240)
    if probe() == "up":
        tg("✅ sbm-tools поднялся после включения.")
        save({})
        return
    r = ctl("reboot")
    tg(f"🔴 sbm-tools всё ещё молчит после включения. Принудительная перезагрузка (reboot) {r}.")
    st["acted"] = st["notified"] = time.time()
    save(st)
    time.sleep(240)
    res = probe()
    tg("✅ sbm-tools поднялся после перезагрузки." if res == "up" else
       f"🔴 sbm-tools не поднялся и после перезагрузки (проверка: {res}). Дальше — поддержка Aeza; сторож повторит не раньше чем через 15 минут.")
    if res == "up":
        save({})


if __name__ == "__main__":
    sys.exit(main())
