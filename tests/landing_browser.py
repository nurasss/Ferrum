"""Отправка формы лендинга реальным браузером (Edge через Playwright).

    python tests/landing_browser.py new     # новый уникальный адрес на example.invalid
    python tests/landing_browser.py repeat  # тот же адрес ещё раз

BrowserContext создаётся с ignore_https_errors=True: проверка доверия к
сертификату отключена ТОЛЬКО в этом тестовом браузере и только для локального
стенда https://ferrum.localhost:19443/ (CA Caddy не добавляется в систему).
"""

import json
import secrets
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

URL = "https://ferrum.localhost:19443/"
STATE = Path(__file__).resolve().parent / "preview" / "runtime-landing" / "submitted.json"
PROVIDER = "Яндекс Почта"


def main(mode: str) -> int:
    if mode == "new":
        email = f"accept-{secrets.token_hex(4)}@example.invalid"
        STATE.write_text(json.dumps({"email": email, "provider": PROVIDER}), encoding="utf-8")
    else:
        email = json.loads(STATE.read_text(encoding="utf-8"))["email"]
    posts = []
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge")
        ctx = browser.new_context(ignore_https_errors=True)  # только локальный стенд
        page = ctx.new_page()
        page.on("response", lambda r: posts.append((r.request.method, r.url, r.status))
                if r.request.method == "POST" else None)
        page.goto(URL, wait_until="networkidle")
        print("page:", page.url, "| title:", page.title())
        page.fill("#email", email)
        page.get_by_label(PROVIDER, exact=True).check()
        page.get_by_role("button", name="Встать в лист ожидания").click()
        ok = page.get_by_role("status").filter(has_text="Вы в списке")
        ok.wait_for(timeout=15000)
        print("success message:", ok.inner_text().strip())
        browser.close()
    print("email:", email, "| provider:", PROVIDER)
    for method, url, status in posts:
        print(f"browser {method} {url} -> {status}")
    wl = [s for _, u, s in posts if u.endswith("/api/waitlist")]
    return 0 if wl and all(s == 200 for s in wl) else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "new"))
