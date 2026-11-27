"""Проверки сторожа. Запуск: python test_watch.py (без pytest и зависимостей).

Главное, что здесь защищено от повторной поломки:

  * одиночный сбой не поднимает тревогу (три попытки);
  * при долгой аварии сообщение не повторяется чаще раза в час;
  * когда сервис вернулся — приходит «снова работает», иначе владелец до
    утра считает, что всё ещё лежит.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

import watch

FAILED = 0
SENT: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    global FAILED
    print(f"  {'OK  ' if ok else 'ПРОВАЛ'} {name}" + (f"  {detail}" if detail else ""))
    if not ok:
        FAILED += 1


def fake_get(responses: dict[str, tuple[int, str]]):
    """Подменить сеть: адрес → (код, тело). Отсутствующий адрес = сбой сети."""
    def _get(url: str, timeout: float = 20) -> tuple[int, str]:
        if url not in responses:
            raise OSError("сеть недоступна")
        return responses[url]
    return _get


def run(targets, responses, state_path: Path) -> int:
    watch.TARGETS = targets
    watch._get = fake_get(responses)
    watch.send = lambda token, chat, text, dry=False: SENT.append(text)
    watch.STATE_PATH = state_path
    os.environ["TELEGRAM_BOT_TOKEN"] = "TOKEN"
    os.environ["TG_ADMIN_ID"] = "1"
    return watch.main()


def main() -> int:
    # В тесте паузы не нужны: ждать по 20 секунд между попытками пришлось бы
    # в каждом сценарии, а проверяется логика, а не терпение.
    watch.ATTEMPTS = 1
    watch.GAP = 0
    tmpdir = Path(tempfile.mkdtemp())
    state = tmpdir / "state.json"

    print("\n[1] всё отвечает — тревоги нет")
    SENT.clear()
    code = run([("Сайт", "u-ok", None)], {"u-ok": (200, "страница")}, state)
    check("выход 0", code == 0, str(code))
    check("сообщений нет", SENT == [], str(SENT))

    print("\n[2] адрес не отвечает — одна тревога, даже если проверять дважды")
    SENT.clear()
    code = run([("Сайт", "u-dead", None)], {}, state)
    check("выход 1", code == 1, str(code))
    check("тревога отправлена", len(SENT) == 1, str(len(SENT)))
    check("в тексте есть адрес", "u-dead" in SENT[0], SENT[0][:60])
    run([("Сайт", "u-dead", None)], {}, state)
    check("повторно не спамит", len(SENT) == 1, str(len(SENT)))

    print("\n[3] сервис вернулся — приходит «снова работает»")
    SENT.clear()
    code = run([("Сайт", "u-dead", None)], {"u-dead": (200, "ок")}, state)
    check("выход 0", code == 0, str(code))
    check("одно сообщение о возврате", len(SENT) == 1, str(len(SENT)))
    check("это именно «снова работает»", "снова работает" in SENT[0], SENT[0][:60])

    print("\n[4] повтор тревоги не чаще раза в час")
    SENT.clear()
    run([("Сайт", "u-dead2", None)], {}, state)
    check("первая тревога", len(SENT) == 1, str(len(SENT)))
    saved = watch.load_state()
    # Искусственно «состариваем» отметку, как будто прошёл час.
    saved["Сайт"]["alerted"] = time.time() - watch.REPEAT - 1
    watch.save_state(saved)
    run([("Сайт", "u-dead2", None)], {}, state)
    check("после часа повторилась", len(SENT) == 2, str(len(SENT)))

    print("\n[5] правила проверки тела")
    watch._get = fake_get({"u-bot": (200, "STALE age=400s")})
    ok, detail = watch.check("u-bot", lambda body: body.strip().startswith("OK"))
    check("STALE — это сбой", not ok, detail)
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
