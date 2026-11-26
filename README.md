# Diákmunka-értesítő

[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Docker Compose](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](https://www.docker.com/)
[![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Licenc: MIT](https://img.shields.io/badge/Licenc-MIT-blue.svg)](LICENSE)

**Verzió:** `0.2.0` · **Állapot:** fejlesztés alatt

Docker Compose alapú háttérszolgáltatás, amely magyar diákszövetkezetek álláshirdetéseit gyűjti, normalizálja és PostgreSQL adatbázisban tárolja, majd a beállított szűrési feltételek alapján Telegram-értesítéseket küld.

## Funkciók

- 6 diákszövetkezet periodikus monitorozása (10 perces ciklusidő).
- SHA-256 fingerprint alapú deduplikáció.
- Normalizált adattárolás (bruttó órabér, egységes városnevek, távmunka státusz).
- Személyre szabható Telegram-szűrő (város, távmunka, minimum órabér, kulcsszavak).
- Rugalmas kézbesítés: azonnali értesítés vagy időzített napi összefoglaló.
- Automatikus hirdetés-életciklus: hiányos futás elleni védelem, deaktiválás és 90 napos adattakarítás.
- Hibatűrő működés: egyetlen forrás vagy hálózati kérés hibája nem akasztja meg a többi scraper futását.

## Támogatott források

| Forrás | Weboldal | Adatgyűjtés módja | Lefedettség |
| :--- | :--- | :--- | :--- |
| Schönherz | [schonherz.hu](https://www.schonherz.hu/) | HTML scraping | Budapest, Debrecen |
| Meló-Diák | [melodiak.hu](https://www.melodiak.hu/) | REST API | Országos |
| Mind-Diák | [minddiak.hu](https://minddiak.hu/) | HTML scraping | Országos |
| MADS | [mads.hu](https://mads.hu/) | HTML + JSON-LD | Országos |
| MŰISZ | [muisz.hu](https://muisz.hu/) | Angular Universal (SSR) | Országos |
| WHC Student | [whc.hu](https://whc.hu/student/allasok) | HTML + AJAX + Sitemap | Országos |

## Működés

```text
Források → HTTPX scraperek → Normalizálás → PostgreSQL (Deduplikáció)
                                                   ↓
Telegram felhasználó ← Bot értesítő ← FilterEngine (Szűrés)
```

1. **Adatgyűjtés:** 10 percenként lekérdezi a 6 forrásoldalt (`src/scrapers/`: `schonherz.py`, `melodiak.py`, `minddiak.py`, `mads.py`, `muisz.py`, `whc.py`).
2. **Normalizálás és tárolás:** Kiszűri a duplikátumokat, menti vagy frissíti a rekordokat, majd elvégzi az elavult hirdetések deaktiválását és a 90 napos takarítást (`src/database.py`).
3. **Szűrés és értesítés:** Összeveti az új vagy először részletoldallal gazdagított állásokat az aktív Telegram-szűrőkkel (azonnal vagy napi összefoglalóként).

### Projektfelépítés

- `src/main.py`: Belépési pont, 10 perces `scrape_cycle()`, 1 perces `digest_cycle()`, Telegram polling szál és `SIGTERM` leállítás.
- `src/config.py`, `src/schemas.py`: Környezeti konfiguráció (`Settings`) és Pydantic v2 adatmodell (`JobPostingCreate`, SHA-256 `fingerprint`).
- `src/database.py`, `sql/init.sql`: PostgreSQL kapcsolat, futásidejű sémaszinkron (`ensure_runtime_schema()`), upsert, életciklus-kezelés, `v_source_statistics` nézet és zárolások.
- `src/scrapers/`: `BaseScraper` (`base.py`) és a 6 portáladapter (`schonherz.py`, `melodiak.py`, `minddiak.py`, `mads.py`, `muisz.py`, `whc.py`).
- `src/services/`: Normalizálás (`normalizer.py`), szűrés/kézbesítés (`filter_engine.py`), Telegram küldés (`notifier.py`) és bot parancskezelés (`telegram_bot.py`).

## Állások életciklus-kezelése és adatbázis

- **Hiányos letöltés elleni védelem (`last_scrape_complete`):** A `BaseScraper` minden futás elején `last_scrape_complete = False` értékkel indul, és `fetch_jobs()` csak teljes, hiba-, karbantartási oldal- és lapozási csonkolás nélküli bejárás végén állítja `True`-ra (pl. `WhcScraper` esetén a teljes AJAX listázás `listing_complete` eredményétől függően, `MindDiakScraper` esetén `bool(jobs)` alapján). Ha a jelző `False`, a `scrape_cycle()` kihagyja a forráshoz tartozó elavult hirdetések inaktiválását.
- **Automatikus deaktiválás (`deactivated_at`) és arány-védelem:** Teljes körű letöltés után a `deactivate_stale_jobs()` a 120 perces türelmi időn (`grace_minutes=120`) túl nem látott aktív hirdetéseket inaktívvá teszi (`is_active = FALSE`, `deactivated_at` beállítása), a hozzájuk tartozó függő (`QUEUED`, `FAILED`) `notification_logs` sorokat pedig `SKIPPED` állapotba állítja. Ha az adatbázisban legalább 5 aktív hirdetés szerepel az adott forrásnál, de a begyűjtött egyedi állások száma ezek kevesebb mint 50%-a, az arány-védelem kihagyja az inaktiválást.
- **Újraaktiválás:** Ha egy korábban inaktivált állás később újra megjelenik a forrásoldalon, a `save_scraped_jobs()` (`ON CONFLICT (fingerprint) DO UPDATE`) visszaállítja az `is_active = TRUE` és `deactivated_at = NULL` értékeket, és frissíti a `last_seen_at` időbélyeget anélkül, hogy duplikált új-értesítést küldene.
- **Utólagos részletoldal-gazdagítás (`details_fetched`, `enriched_transition`):** A `WhcScraper` (`src/scrapers/whc.py`) a teljes AJAX listázás mellett példányszintű TTL-cache-t használ, és ciklusonként legfeljebb `MAX_DETAIL_FETCHES_PER_CYCLE = 40` részletoldalt kér le. A keret kimerülésekor vagy átmeneti lekérési hiba esetén a fennmaradó kártyák az alapadatokkal és `details_fetched = FALSE` jelzővel mentődnek (HTTP 404/410 válasz esetén a lejárt hirdetés kimarad). A későbbi ciklusokban a már gazdagított (`details_fetched = TRUE`) rekordok adatai védve maradnak a részletadat nélküli felülírástól; amikor pedig egy `details_fetched = FALSE` állás először kap részletadatokat, az `enriched_transition` jelző alapján a `FilterEngine` újraértékeli a szűrőkhöz (a `notification_logs` egyediségének megőrzésével).
- **90 napos automatikus adattakarítás (`cleanup_expired_jobs`):** Minden `scrape_cycle()` végén lefutó karbantartás véglegesen törli azokat az inaktív hirdetéseket (`is_active = FALSE`), amelyeknél `COALESCE(deactivated_at, last_seen_at)` régebbi 90 napnál (`retention_days=90`), `ON DELETE CASCADE` módon törölve a régi értesítési naplókat is — kivéve azokat a rekordokat, amelyekhez aktív `SENDING` állapotú kézbesítés tartozik.
- **`v_source_statistics` adatbázis-nézet:** A `sql/init.sql` és az `ensure_runtime_schema()` által is karbantartott statisztikai nézet forrásonként összesíti az állásállományt (Adminerben és elemzésekhez):
  - `source_id`, `source_code`, `source_name`: a forrás azonosítói és megnevezése;
  - `active_jobs_count`: az aktív (`is_active = TRUE`) hirdetések darabszáma;
  - `expired_jobs_count`: az inaktív (`is_active = FALSE`) hirdetések darabszáma;
  - `avg_hourly_wage`: az aktív, órabérrel rendelkező hirdetések kerekített átlagos minimum órabére (`INT`);
  - `last_scraped_at`: a forrás utolsó sikeres mentésének időpontja.

## Telepítés és indítás

### Követelmények
- Docker Engine és Docker Compose plugin
- Telegram Bot token ([@BotFather](https://t.me/BotFather))

### Lépések

1. Repository klónozása:
   ```sh
   git clone https://github.com/tothfa/job-notifier.git
   cd job-notifier
   ```

2. Környezeti változók beállítása:
   ```sh
   cp .env.example .env
   ```
   Állítsd be a `.env` fájlban az adatbázis adatokat (`DB_USER`, `DB_PASSWORD`, `DB_NAME`) és a `TELEGRAM_BOT_TOKEN`-t.

3. Szolgáltatás indítása:
   ```sh
   docker compose up -d --build
   ```

## Környezeti változók

| Változó | Kötelező | Alapértelmezett | Leírás |
| :--- | :---: | :---: | :--- |
| `DB_USER` | Igen | - | PostgreSQL felhasználónév |
| `DB_PASSWORD` | Igen | - | PostgreSQL jelszó |
| `DB_NAME` | Igen | - | Adatbázis neve |
| `DB_HOST` | Igen | `postgres` | Adatbázis hostnév Docker hálózaton |
| `DB_PORT` | Nem | `5432` | Adatbázis port |
| `TELEGRAM_BOT_TOKEN` | Igen | - | Telegram Bot API token |
| `LOG_LEVEL` | Nem | `INFO` | Naplózási szint |

> Megjegyzés: Az `ENV_FILE` környezeti változóval felülírható az alapértelmezett `.env` fájl útvonala (üres érték esetén a `Settings` nem olvas be `.env` fájlt, ami az offline tesztekhez is hasznos).

## Telegram-parancsok

| Parancs | Leírás |
| :--- | :--- |
| `/start`, `/help` | Súgó megjelenítése |
| `/filter` | Szűrő beállítása vagy módosítása |
| `/myfilter` | Aktív szűrő megtekintése |
| `/notify` | Értesítési mód lekérdezése |
| `/notify instant` | Azonnali értesítés minden új találatról |
| `/notify daily HH:MM` | Napi összefoglaló adott időpontban (pl. `/notify daily 20:00`) |
| `/notify retry` | Sikertelen összefoglalók újrapróbálása |
| `/stopfilter` | Értesítések szüneteltetése |
| `/cancel` | Folyamatban lévő beállítás megszakítása |

## Üzemeltetés

Konténerek állapota:
```sh
docker compose ps
```

Naplók követése:
```sh
docker compose logs -f bot-service
```

Leállítás az adatok megőrzésével:
```sh
docker compose down
```

Az adatbázis táblái és a `v_source_statistics` nézet a Compose stackhez tartozó helyi Adminer felületen (`http://localhost:8080`) is megtekinthetők.

## Tesztelés

A projekt offline `pytest` egység- és viselkedéstesztekkel rendelkezik (minden hálózati és adatbázis-I/O mockolt, a `tests/conftest.py` pedig `ENV_FILE=""` beállítással gondoskodik róla, hogy az élő `.env` ne töltődjön be).

- **Függőségek és konfiguráció:** `requirements-dev.txt` (`pytest>=8.0.0`), `pyproject.toml` (`pythonpath = ["src"]`, `testpaths = ["tests"]`, `addopts = "-q --capture=sys"`).
- **A `tests/` könyvtár felépítése:**
  - `tests/conftest.py`: biztonságos teszt környezeti változók beállítása
  - `tests/test_config.py`: `Settings` és `ENV_FILE` betöltési tesztek
  - `tests/test_database.py`: upsert, `details_fetched` gazdagítás, deaktiválás, 90 napos adattakarítás és digest/retry tesztek
  - `tests/test_scrape_cycle.py`: `scrape_cycle()`, `last_scrape_complete`, arány-védelem és karbantartás/hibaoldal-felismerés tesztjei
  - `tests/test_whc_scraper.py`: `WhcScraper` AJAX/HTML/sitemap feldolgozás, részletoldal-gazdagítás és TTL-cache tesztjei
  - `tests/fixtures/`: offline HTML, XML és JSON tesztadatok

Helyi tesztkörnyezet létrehozása és futtatása:
```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
python3 -m compileall -q src tests
.venv/bin/pytest
```

## Licenc

[MIT](LICENSE)
