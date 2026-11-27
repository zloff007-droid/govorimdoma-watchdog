"""Сторож, который живёт вне нашего сервера — в GitHub Actions.

Зачем он нужен. Штатный сторож (`tools/watchdog.py`) запускается на рабочем
компьютере владельца и работает только при входе в систему: ночью и в
выходные его нет. А 23.11.2026 провайдер удалил VPS целиком — сторож внутри
сервера такого не увидит в принципе, потому что умрёт вместе с ним. Нужна
третья точка, которая не является ни сервером, ни компьютером.

Как устроено. GitHub Actions раз в 10 минут запускает этот файл на своей
машине. Тот проверяет три адреса и, если что-то не отвечает, пишет в Telegram
напрямую через Bot API — со своей стороны, не с нашего сервера. Значит
тревога придёт, даже если сервер, бот и компьютер недоступны одновременно.

Почему без SSH и без paramiko: у бота есть адрес
https://pay.govorimdoma.ru/bot.txt, который отдаёт его состояние одной
строкой (`OK age=12s`). Этого достаточно, а зависимостей — ноль.

Три попытки на проверку нужны потому, что одиночный сетевой сбой не должен
поднимать владельца среди ночи. Тревога уходит, только если адрес не
ответил все три раза.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# Что проверяем. Третий элемент — как понять, что ответ «здоровый».
#   None        — достаточно кода 200 и непустого тела
#   строка      — эта строка обязана быть в теле
#   функция     — своя проверка тела
TARGETS: list[tuple[str, str, object]] = [
    ("Сайт", "https://govorimdoma.ru/", None),
    ("Оплата", "https://pay.govorimdoma.ru/health", '"status"'),
    ("Бот", "https://pay.govorimdoma.ru/bot.txt", lambda body: body.strip().startswith("OK")),
]

ATTEMPTS = 3          # сколько раз пробуем, прежде чем поднимать тревогу
GAP = 20              # пауза между попытками, секунды
UA = "GovorimDoma-github-watchdog/1.0 (+https://govorimdoma.ru)"
STATE_PATH = Path(os.environ.get("WATCH_STATE", "state.json"))

# Тревога повторяется не чаще раза в час: иначе при долгой аварии Telegram
# превращается в ленту, и её перестают читать.
REPEAT = 3600


def _get(url: str, timeout: float = 20) -> tuple[int, str]:
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status, response.read(4000).decode("utf-8", "replace")


def check(url: str, rule: object, attempts: int = ATTEMPTS, gap: float = GAP) -> tuple[bool, str]:
    """Проверить адрес. Возвращает «здоров» и причину словами."""
    last = "нет попыток"
    for attempt in range(1, attempts + 1):
        try:
            status, body = _get(url)
            if status != 200:
                last = f"HTTP {status}"
            elif rule is None and body.strip():
                return True, "HTTP 200"
            elif rule is None:
                last = "HTTP 200, но тело пустое"
            elif callable(rule):
                if rule(body):
                    return True, body.strip()[:60]
                last = f"тело не то: {body.strip()[:60]!r}"
            elif isinstance(rule, str):
                if rule in body:
                    return True, f"HTTP 200, есть {rule}"
                last = f"в теле нет {rule!r}"
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
        if attempt < attempts:
            time.sleep(gap)
    return False, last


def send(token: str, chat: str, text: str, dry: bool = False) -> None:
    if dry:
        print(f"    [telegram не отправляю] {text}")
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = json.dumps({"chat_id": chat, "text": text,
                       "disable_web_page_preview": True}).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            response.read(200)
        # Печатаем подтверждение: иначе в логе Actions не отличить «сообщение
        # ушло» от «сообщение не понадобилось».
        print("    telegram: сообщение принято")
    except Exception as e:  # noqa: BLE001
        print(f"    telegram не принял сообщение: {type(e).__name__}: {e}")


def load_state() -> dict:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(STATE_PATH)
    except OSError as e:
        print(f"    состояние не сохранилось: {e}")


def main() -> int:
    dry = "--dry-run" in sys.argv or not os.environ.get("TELEGRAM_BOT_TOKEN")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("TG_ADMIN_ID", "").split(",")[0].strip()
    short = "--short" in sys.argv   # меньше попыток: удобно для ручной проверки

    attempts = 1 if short else ATTEMPTS
    gap = 1 if short else GAP

    state = load_state()
    now = time.time()
    broken: list[str] = []
    print(f"сторож GitHub: {time.strftime('%d.%m %H:%M:%S', time.localtime(now))}"
          f"{' (dry-run)' if dry else ''}")

    for name, url, rule in TARGETS:
        ok, detail = check(url, rule, attempts=attempts, gap=gap)
        mark = "OK  " if ok else "СБОЙ"
        print(f"  {mark} {name}: {detail}")

        entry = state.get(name) or {}
        if ok:
            if entry.get("down"):
                send(token, chat, f"✅ {name} снова работает.\n{detail}", dry)
                entry = {}
            else:
                entry["down"] = False
            entry.pop("alerted", None)
            state[name] = entry
            continue

        broken.append(f"{name}: {detail}")
        entry["down"] = True
        last_alert = float(entry.get("alerted") or 0)
        if now - last_alert >= REPEAT:
            send(token, chat,
                 f"🔴 {name} не отвечает\n{url}\n{detail}\n"
                 f"проверка: GitHub Actions, {time.strftime('%d.%m %H:%M', time.localtime(now))}",
                 dry)
            entry["alerted"] = now
        state[name] = entry

    save_state(state)
    if broken:
        print("итог: " + "; ".join(broken))
        return 1
    print("итог: всё отвечает")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
