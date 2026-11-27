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

Где хранится состояние. В issues этого же репозитория: открытый issue
«Авария: <что>» и есть признак «сейчас лежит». Первая версия держала состояние
в кэше Actions, и это оказалось ненадёжным: собственный пост-шаг сохраняет
кэш под тем же ключом, и второй шаг падает с «Unable to reserve cache».
Issue не имеет этого изъяна, заодно даёт историю аварий и остаётся на виду,
пока проблему не починили.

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
TITLE = "🔴 Авария: {}"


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
        print(f"    [telegram не отправляю] {text.splitlines()[0]}")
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


# --------------------------------------------------------------- issue-состояние

def gh(path: str, method: str = "GET", data: dict | None = None) -> dict | list | None:
    """Запрос к API GitHub токеном самого workflow. Нет токена — режим тишины."""
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return None
    body = json.dumps(data).encode("utf-8") if data is not None else None
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}{path}", data=body, method=method,
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/vnd.github+json",
                 "User-Agent": UA,
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            raw = response.read()
            return json.loads(raw) if raw else {}
    except Exception as e:  # noqa: BLE001
        print(f"    github api {method} {path}: {type(e).__name__}: {e}")
        return None


def open_incidents() -> dict[str, int]:
    """Открытые аварии: заголовок → номер issue."""
    issues = gh("/issues?state=open&per_page=100") or []
    result = {}
    if isinstance(issues, list):
        for issue in issues:
            title = (issue.get("title") or "").strip()
            if title.startswith("🔴 Авария:"):
                result[title] = int(issue["number"])
    return result


def main() -> int:
    dry = "--dry-run" in sys.argv or not os.environ.get("TELEGRAM_BOT_TOKEN")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("TG_ADMIN_ID", "").split(",")[0].strip()
    short = "--short" in sys.argv   # меньше попыток: удобно для ручной проверки

    attempts = 1 if short else ATTEMPTS
    gap = 1 if short else GAP

    incidents = open_incidents()
    broken: list[str] = []
    print(f"сторож GitHub: {time.strftime('%d.%m %H:%M:%S', time.localtime())}"
          f"{' (dry-run)' if dry else ''}; открытых аварий: {len(incidents)}")

    for name, url, rule in TARGETS:
        ok, detail = check(url, rule, attempts=attempts, gap=gap)
        print(f"  {'OK  ' if ok else 'СБОЙ'} {name}: {detail}")
        title = TITLE.format(name)

        if ok:
            if title in incidents:
                gh(f"/issues/{incidents[title]}/comments", "POST",
                   {"body": f"Проверка снова проходит: {detail}"})
                gh(f"/issues/{incidents[title]}", "PATCH",
                   {"state": "closed", "state_reason": "completed"})
                print("    авария закрыта")
                send(token, chat, f"✅ {name} снова работает.\n{detail}", dry)
            continue

        broken.append(f"{name}: {detail}")
        if title in incidents:
            print(f"    авария уже открыта (#{incidents[title]}), не дублирую")
            continue
        created = gh("/issues", "POST", {
            "title": title,
            "body": (f"Проверка не проходит.\n\nАдрес: {url}\nПричина: {detail}\n"
                     f"Время: {time.strftime('%d.%m.%Y %H:%M', time.localtime())}\n\n"
                     "Закроется само, когда проверка снова пройдёт."),
        })
        number = created.get("number") if isinstance(created, dict) else None
        if number:
            print(f"    открыта авария #{number}")
        send(token, chat, f"🔴 {name} не отвечает\n{url}\n{detail}", dry)

    if broken:
        print("итог: " + "; ".join(broken))
        return 1
    print("итог: всё отвечает")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
