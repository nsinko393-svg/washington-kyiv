# Вашингтон — Київ

Добірка публікацій про міжнародні відносини та зовнішню політику США. Оновлюється о 09:00 і 19:00 за Києвом.

- `index.html` — сайт (одна сторінка, без збірки).
- `news/sources.yaml` — джерела, теми, стоп-слова, ліміти (15 на головній, 100 на добу). Тут додаються й Telegram-канали: приклад — у кінці файлу.
- `news/collect.py` — збирач.
- `.github/workflows/news.yml` — розклад. Результат лягає в гілку `news-data`, сторінка читає його звідти.
- `news.json` — перша добірка; сайт показує її, доки немає гілки `news-data`.
- `worker/refresh.js` — посередник для кнопки «Оновити»: запускає збір на вимогу відвідувача (Cloudflare Workers, ключ GitHub — лише в його секреті `GITHUB_TOKEN`). Адреса посередника — константа `REFRESH` в `index.html`.
- `archive/РРРР-ММ.json` — постійний архів за місяцями, його показує «Календар». Початкову частину збирач копіює в гілку `news-data` і далі лише доповнює її там.

**Не видаляйте гілку `news-data`: у ній лежить увесь архів.**

## Запуск на GitHub

1. Створити публічний репозиторій і залити в нього ці файли.
2. Settings → Pages → Deploy from a branch → `main`, `/ (root)`.
3. Actions → «Новини» → Run workflow — перший збір. Далі він запускається сам.
4. За бажанням: секрет `ANTHROPIC_API_KEY` (Settings → Secrets and variables → Actions), щоб релевантність оцінювала модель Claude.

## Локально

    pip install -r news/requirements.txt
    python news/collect.py --out news.json
    python -m http.server 8123 --bind 127.0.0.1
