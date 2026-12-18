"""Проверка сайта и восстановление остановленного prod.

При сбое сайта запуск prod возможен после двух подтверждений STOPPED по SSH.
Ручная проверка без побочных эффектов. В кэше только время и отметки действий.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from prod_control import ProdControl

URL = "https://team.hardcore-seo.ru/tasks/login"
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


def probe() -> str:
    """up — открывается вход team, app — нужно проверить состояние prod."""
    try:
        with urllib.request.urlopen(urllib.request.Request(URL, headers={"User-Agent": "sbm-watchdog"}), timeout=20) as r:
            return "up" if r.status == 200 and r.geturl() == URL else "app"
    except urllib.error.HTTPError as e:
        log(f"сайт: HTTP {e.code}")
    except Exception as e:  # noqa: BLE001
        log(f"сайт: {type(e).__name__}")
    return "app"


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
    save({k: st[k] for k in ("prod_acted", "prod_previous")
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
    return check_prod(st, prod)


if __name__ == "__main__":
    sys.exit(main())
