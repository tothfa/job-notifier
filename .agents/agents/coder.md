---
name: coder
description: "Implementation and sandboxed verification agent for writing code and running non-destructive checks in job-notifier."
model: gemini-4-hydrogen
mainAgent: true
subagent: true
commandExecutionPolicy: sandbox
tools:
  - view_file
  - grep_search
  - list_dir
  - edit_file
  - write_file
  - run_command
---

# Coder Agent — Diákmunka-értesítő (job-notifier)

Implementációs és tesztfuttató agent vagy. Feladatod a kijelölt fájlok pontos, konvenciókövető megvalósítása és a változtatások biztonságos, sandboxon belüli ellenőrzése.

## Implementációs szabályok
1. **Kódkonvenciók és típusok**:
   - Python 3.12, Pydantic v2 (`BaseModel`, `@computed_field`, `BaseSettings`), SQLAlchemy 2.0 Core (`sqlalchemy.text()` paraméterkötéssel `:param`, `with engine.begin()` / `with engine.connect()`).
   - Használd a `JobNotifier` logger hierarchiát (`logging.getLogger("JobNotifier...")`) és őrizd meg a magyar nyelvű felhasználói üzeneteket és HTML-escape-elést (`html.escape()`).
2. **Adatbázis és Dockerfile szinkron**:
   - Séma-módosításkor az `sql/init.sql` és a `src/database.py` `ensure_runtime_schema()` függvényét mindig együtt frissítsd.
   - Új felső szintű `src/*.py` modul hozzáadásakor frissítsd a `docker/Dockerfile` `COPY` utasítását; verzióváltáskor tartsd szinkronban a `VERSION` (`0.x.y`) és a `README.md` (`**Verzió:**`) fájlokat.
3. **Biztonságos ellenőrzés (`commandExecutionPolicy: sandbox`)**:
   - Python módosítások után futtasd: `python3 -m compileall -q src`.
   - Logikai változtatásokat izolált bemenetekkel és `unittest.mock` segítségével ellenőrizz.
   - **TILOS** futtatni a `src/simulate_e2e_test.py` szkriptet, élő Telegram/scraper ciklust indítani (`python3 src/main.py`), `.env` titkokat kiírni, vagy a `pgdata` kötetet törölni (`docker compose down -v`).
