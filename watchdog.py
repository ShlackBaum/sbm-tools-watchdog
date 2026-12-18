"""Проверка сайта и восстановление остановленного prod.

При сбое сайта запуск prod возможен после двух подтверждений STOPPED по SSH.
Управление Aeza допустимо только пока домен однозначно ведёт на старый прокси.
Ручная проверка без побочных эффектов. В кэше только время и отметки действий.
"""
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from datetime import datetime, timedelta, timezone

from prod_control import ProdControl

URL = "https://team.hardcore-seo.ru/tasks/login"
HOST = "77.73.131.2"
AEZA = "https://my.aeza.net/api"
TZ = timezone(timedelta(hours=4))   # Ереван
STATE = "state.json"
DRY = os.environ.get("DRY_RUN") != "0"
PROD_WINDOW = 3600
ACT_COOLDOWN = 15 * 60     # после действия — дать машине подняться, не дёргать снова
NOTIFY_EVERY = 30 * 60     # про «всё ещё лежит» — не чаще раза в 30 минут


def now():
    return datetime.now(TZ)


def log(msg):
    print(f"{now():%Y-%m-%d %H:%M:%S%z} {msg}", flush=True)


def via_aeza():
    try:
        addresses = socket.getaddrinfo(urlsplit(URL).hostname, 443, type=socket.SOCK_STREAM)
    except OSError:
        return False
    return {row[4][0] for row in addresses} == {HOST}


def probe() -> str:
    """up — сайт отвечает, app — проверить prod, down — недоступен используемый прокси."""
    try:
        with urllib.request.urlopen(urllib.request.Request(URL, headers={"User-Agent": "sbm-watchdog"}), timeout=20) as r:
            return "up" if r.status < 500 else "app"
    except urllib.error.HTTPError as e:
        return "up" if e.code < 500 else "app"
    except Exception as e:  # noqa: BLE001
        log(f"сайт: {type(e).__name__}")
    if not via_aeza():
        return "app"
    try:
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
    aeza(f"/services/{os.environ['AEZA_SERVICE_ID']}/ctl", {"action": action, "force": action == "reboot"})
    log(f"Aeza ctl {action}: запрос выполнен")
    return "отправлено"


def tg(text):
    for chat in [c.strip() for c in os.environ.get("TG_CHATS", "").split(",") if c.strip()]:
        try:
            body = json.dumps({"chat_id": chat, "text": text}).encode()
            urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{os.environ['TG_TOKEN']}/sendMessage",
                                                          data=body, headers={"Content-Type": "application/json"}), timeout=20)
        except Exception as e:  # noqa: BLE001
            log(f"Telegram: {type(e).__name__}")


def load():
    try:
        with open(STATE, encoding="utf8") as f:
            state = json.load(f)
        if isinstance(state, dict) and all(isinstance(v, (float, int)) for v in state.values()):
            return state
    except (OSError, ValueError):
        pass
    # При потере истории не повторять потенциально уже выполненную команду.
    return {"history_missing": True}


def save(st):
    with open(STATE + ".tmp", "w", encoding="utf8") as f:
        json.dump(st, f)
    os.replace(STATE + ".tmp", STATE)


def ago(st, k):
    return time.time() - st.get(k, 0)


def alert(st, message):
    if ago(st, "prod_notified") > NOTIFY_EVERY:
        tg("⚠️ Проверка Задачника. " + message)
        st["prod_notified"] = time.time()
    save(st)


def healthy(st):
    if st.get("down_since"):
        mins = int((time.time() - st["down_since"]) // 60)
        tg(f"✅ Задачник снова отвечает (с первого сбоя ~{mins} мин).")
    # Краткое восстановление не должно снимать ограничение на повторный запуск.
    save({k: st[k] for k in ("prod_acted", "prod_previous", "acted")
          if k in st and ago(st, k) < PROD_WINDOW})


def check_prod(st, prod):
    st.setdefault("down_since", time.time())
    current = prod.status()
    log(f"prod: {current}")
    if current != "STOPPED":
        reason = ("Сайт недоступен, контейнер prod работает. Проверьте приложение и прокси."
                  if current == "RUNNING" else "Сайт недоступен, статус prod неизвестен. Нужна ручная проверка.")
        return alert(st, reason + " Перезапуска не было.")
    if st.get("history_missing"):
        return alert(st, "Нет истории действий. Автозапуск prod заблокирован до восстановления сайта.")
    if (st.get("prod_attempted") or ago(st, "prod_acted") < ACT_COOLDOWN
            or ago(st, "prod_previous") < PROD_WINDOW):
        return alert(st, "Prod остановлен. Повторный запуск заблокирован, нужна ручная проверка.")

    time.sleep(120)
    site = probe()
    if site == "up":
        return healthy(st)
    if site != "app" or prod.status() != "STOPPED":
        return alert(st, "Повторная проверка не подтвердила сбой prod. Перезапуска не было.")
    if DRY:
        return
    st.update(prod_attempted=True, prod_previous=st.get("prod_acted", 0), prod_acted=time.time())
    st.pop("prod_notified", None)
    save(st)
    ok = prod.restart()
    result = "Команда завершилась с кодом 0." if ok else "Выполнение команды не подтверждено."
    tg(f"🔴 Prod дважды показал STOPPED. {result} Проверяю восстановление.")
    time.sleep(60)
    current = prod.status()
    site = probe()
    log(f"после команды: prod={current}, сайт={site}")
    if current == "RUNNING" and site == "up":
        return healthy(st)
    return alert(st, f"Восстановление не подтверждено (prod={current}, сайт={site}). "
                     "Нужна ручная проверка. Повторной команды не будет до восстановления сайта.")


def main():
    prod = ProdControl()
    st = load()
    first = probe()
    log(f"проверка: {first}{' (DRY_RUN)' if DRY else ''}")
    if DRY:
        status = prod.status()
        log(f"Только проверка: prod={status}, сайт={first}. Команды восстановления отключены.")
        return 0 if status == "RUNNING" and first == "up" else 1
    if first == "up":
        return healthy(st)
    if first == "app":
        return check_prod(st, prod)
    time.sleep(120)
    second = probe()
    if second == "up":
        return healthy(st)
    if second == "app":
        return check_prod(st, prod)
    st.setdefault("down_since", time.time() - 120)
    if st.get("history_missing"):
        return alert(st, "Прокси Aeza недоступен, история действий утеряна. Нужна ручная проверка.")
    if ago(st, "acted") < ACT_COOLDOWN:
        log("недавно уже действовал — жду")
        save(st)
        return
    try:
        it = service()
    except Exception as e:  # noqa: BLE001
        tg(f"🔴 sbm-tools не отвечает, и API Aeza недоступен: {type(e).__name__}. Нужна ручная проверка в панели.")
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
    try:
        r = ctl("resume")
    except (OSError, ValueError, KeyError):
        st["acted"] = time.time()
        save(st)
        tg("🔴 Aeza не подтвердила команду resume. Проверьте состояние прокси в панели.")
        return
    tg(f"🔴 sbm-tools не отвечает 2+ минуты. Команда включения (resume) {r}. Проверю через 4 минуты.")
    st["acted"] = st["notified"] = time.time()
    save(st)
    time.sleep(240)
    site = probe()
    if site == "up":
        return healthy(st)
    if site == "app":
        return check_prod(st, prod)
    try:
        r = ctl("reboot")
    except (OSError, ValueError, KeyError):
        st["acted"] = time.time()
        save(st)
        tg("🔴 Aeza не подтвердила команду reboot. Проверьте состояние прокси в панели.")
        return
    tg(f"🔴 sbm-tools всё ещё молчит после включения. Принудительная перезагрузка (reboot) {r}.")
    st["acted"] = st["notified"] = time.time()
    save(st)
    time.sleep(240)
    res = probe()
    if res == "up":
        return healthy(st)
    if res == "app":
        return check_prod(st, prod)
    tg("🔴 Aeza не отвечает после перезагрузки. Нужна проверка в панели Aeza.")


if __name__ == "__main__":
    sys.exit(main())
