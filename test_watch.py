"""Проверки сторожа. Запуск: python test_watch.py (без pytest и зависимостей).

Главное, что здесь защищено от повторной поломки:

  * одиночный сбой не поднимает тревогу (три попытки);
  * одна авария — один issue и одно сообщение, а не по сообщению каждые
    10 минут (первая версия именно этим и грешила);
  * когда сервис вернулся, issue закрывается и приходит «снова работает» —
    иначе владелец до утра считает, что всё ещё лежит.
"""

from __future__ import annotations

import os
import sys

import watch

FAILED = 0
SENT: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    global FAILED
    print(f"  {'OK  ' if ok else 'ПРОВАЛ'} {name}" + (f"  {detail}" if detail else ""))
    if not ok:
        FAILED += 1


class FakeGitHub:
    """Вместо API GitHub: помнит issues, чтобы проверить переходы состояний."""

    def __init__(self) -> None:
        self.issues: dict[int, dict] = {}
        self.comments: list[str] = []
        self.next_id = 1

    def __call__(self, path: str, method: str = "GET", data: dict | None = None):
        if path.startswith("/issues?state=open"):
            return [{"number": n, "title": i["title"]}
                    for n, i in self.issues.items() if i["state"] == "open"]
        if path == "/issues" and method == "POST":
            number = self.next_id
            self.next_id += 1
            self.issues[number] = {"title": data["title"], "state": "open"}
            return {"number": number}
        if path.endswith("/comments"):
            self.comments.append(data["body"])
            return {}
        if method == "PATCH":
            number = int(path.split("/")[2])
            if number in self.issues:
                self.issues[number]["state"] = data.get("state", "open")
            return {}
        return None


def fake_get(responses: dict[str, tuple[int, str]]):
    """Подменить сеть: адрес → (код, тело). Отсутствующий адрес = сбой сети."""
    def _get(url: str, timeout: float = 20) -> tuple[int, str]:
        if url not in responses:
            raise OSError("сеть недоступна")
        return responses[url]
    return _get


def run(targets, responses, gh) -> int:
    watch.TARGETS = targets
    watch._get = fake_get(responses)
    watch.gh = gh
    watch.send = lambda token, chat, text, dry=False: SENT.append(text)
    os.environ["TELEGRAM_BOT_TOKEN"] = "TOKEN"
    os.environ["TG_ADMIN_ID"] = "1"
    return watch.main()


def main() -> int:
    # Паузы между попытками в тестах не нужны: проверяется логика.
    watch.ATTEMPTS = 1
    watch.GAP = 0

    print("\n[1] всё отвечает — тревоги и аварий нет")
    SENT.clear()
    gh = FakeGitHub()
    code = run([("Сайт", "u-ok", None)], {"u-ok": (200, "страница")}, gh)
    check("выход 0", code == 0, str(code))
    check("сообщений нет", SENT == [], str(SENT))
    check("аварий не открыто", not gh.issues, str(gh.issues))

    print("\n[2] адрес не отвечает — одна авария и одна тревога")
    SENT.clear()
    code = run([("Сайт", "u-dead", None)], {}, gh)
    check("выход 1", code == 1, str(code))
    check("issue открыт", len(gh.issues) == 1, str(gh.issues))
    check("в заголовке название", "Сайт" in list(gh.issues.values())[0]["title"])
    check("тревога отправлена", len(SENT) == 1, str(len(SENT)))
    check("в тексте есть адрес", "u-dead" in SENT[0], SENT[0].splitlines()[0])

    print("\n[3] проверка повторилась — не дублирует ни issue, ни сообщение")
    run([("Сайт", "u-dead", None)], {}, gh)
    check("issue по-прежнему один", len(gh.issues) == 1, str(len(gh.issues)))
    check("сообщений не прибавилось", len(SENT) == 1, str(len(SENT)))

    print("\n[4] сервис вернулся — issue закрыт, пришло «снова работает»")
    SENT.clear()
    code = run([("Сайт", "u-dead", None)], {"u-dead": (200, "ок")}, gh)
    check("выход 0", code == 0, str(code))
    check("issue закрыт", list(gh.issues.values())[0]["state"] == "closed")
    check("одно сообщение о возврате", len(SENT) == 1, str(len(SENT)))
    check("это именно «снова работает»", "снова работает" in SENT[0], SENT[0].splitlines()[0])
    check("в issue добавлен комментарий", len(gh.comments) == 1, str(gh.comments))

    print("\n[5] правила проверки тела")
    watch._get = fake_get({"u-bot": (200, "STALE age=400s")})
    ok, detail = watch.check("u-bot", lambda body: body.strip().startswith("OK"))
    check("STALE — это сбой", not ok, detail)
    watch._get = fake_get({"u-bot": (200, "DOWN container=false")})
    ok, detail = watch.check("u-bot", lambda body: body.strip().startswith("OK"))
    check("DOWN — это сбой", not ok, detail)
    watch._get = fake_get({"u-bot": (200, "OK age=12s")})
    ok, detail = watch.check("u-bot", lambda body: body.strip().startswith("OK"))
    check("OK — это здоров", ok, detail)
    watch._get = fake_get({"u-pay": (200, '{"status": "ok"}')})
    ok, _ = watch.check("u-pay", '"status"')
    check("оплата проверяется по телу", ok)
    watch._get = fake_get({"u-pay": (200, "<html>заглушка хостинга</html>")})
    ok, detail = watch.check("u-pay", '"status"')
    check("заглушка хостинга не проходит", not ok, detail)

    print(f"\nитого: {'всё в порядке' if not FAILED else f'провалов {FAILED}'}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
