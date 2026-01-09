# Поиск ближайших больниц (Санкт‑Петербург) + кратчайший автомобильный маршрут

Проект позволяет:
- задать целевую точку **кликом по карте** или **вводом адреса**;
- найти больницы в заданном радиусе (в метрах) вокруг точки (**PostGIS**);
- построить **автомобильный маршрут** до выбранной больницы или автоматически выбрать **кратчайший** (по длине маршрута) маршрут среди кандидатов (**OSRM**);
- отобразить результаты на карте (**Leaflet**) и показать расстояния.

---

## Состав проекта

- `data_generation.py` — загрузка больниц из OpenStreetMap (amenity=hospital) для Санкт‑Петербурга и импорт в PostGIS.
- `backend/` — API на FastAPI:
  - `main.py` — HTTP API (геокодирование, поиск больниц, маршруты).
  - `db.py` — подключение к PostgreSQL и функции выборки.
  - `requirements.txt` — зависимости.
  - `.env` — конфигурация.
- `frontend/`
  - `index.html` — статическая страница (Leaflet + JS), UI на русском/китайском зависит от версии файла.

---

## Требования

- Python 3.10+ (рекомендуется 3.11)
- PostgreSQL 13+ и расширение **PostGIS**
- Интернет-доступ (по умолчанию используются публичные сервисы):
  - Nominatim для геокодирования адресов
  - OSRM для построения маршрутов

---

## 1) Подготовка базы данных (PostgreSQL + PostGIS)

Создайте БД и включите PostGIS (если ещё не сделано):

```sql
CREATE DATABASE gis_db;
\c gis_db
CREATE EXTENSION IF NOT EXISTS postgis;
```

Таблица для больниц по умолчанию: `public.osm_spb_features`.

---

## 2) Импорт данных больниц в PostGIS

Скрипт `data_generation.py` получает границу Санкт‑Петербурга через OSMnx и выгружает объекты `amenity=hospital`, затем пишет их в таблицу PostGIS.

### 2.1 Установка зависимостей для импорта

Рекомендуется отдельное окружение (можно использовать то же, что для backend):

```bash
pip install osmnx geopandas shapely sqlalchemy psycopg2-binary geoalchemy2
```

### 2.2 Настройка подключения для импорта (PG_CONN)

Скрипт импорта использует переменную окружения `PG_CONN`:

**PowerShell (Windows):**
```powershell
$env:PG_CONN="postgresql+psycopg2://postgres:ВАШ_ПАРОЛЬ@localhost:5432/gis_db"
```

**bash (Linux/macOS):**
```bash
export PG_CONN="postgresql+psycopg2://postgres:ВАШ_ПАРОЛЬ@localhost:5432/gis_db"
```

### 2.3 Запуск импорта

```bash
python data_generation.py
```

Ожидаемый результат — создание/заполнение таблицы `osm_spb_features` (или добавление записей, если таблица существует и пустая).

> Примечание: при повторном импорте возможны конфликты уникальности, если вы не очищали таблицу. Самый простой путь для “перезагрузки” данных:
>
> ```sql
> TRUNCATE TABLE public.osm_spb_features;
> ```

---

## 3) Запуск backend (FastAPI)

### 3.1 Установка зависимостей backend

Перейдите в `backend/` и установите зависимости:

```bash
cd backend
pip install -r requirements.txt
```

### 3.2 Конфигурация backend (`backend/.env`)

```ini
PGHOST=127.0.0.1
PGPORT=5432
PGDATABASE=gis_db
PGUSER=postgres
PGPASSWORD=ВАШ_ПАРОЛЬ

FEATURES_TABLE=osm_spb_features

OSRM_BASE=http://router.project-osrm.org
NOMINATIM_BASE=https://nominatim.openstreetmap.org
NOMINATIM_USER_AGENT=spb-hospital-app/1.0
```



### 3.3 Запуск

```bash
uvicorn main:app --host 127.0.0.1 --port 8000 --reload
```

Проверка:
- `GET http://127.0.0.1:8000/health` → `{"ok": true}`
- `http://127.0.0.1:8000/docs` → Swagger UI

> `GET /` может возвращать 404 — это нормально, если корневой маршрут не реализован.

---

## 4) Запуск frontend

Frontend — статический HTML. Рекомендуется открывать через локальный статический сервер (а не `file://`), чтобы избежать проблем с `fetch`.

---

## API (кратко)

База: `http://127.0.0.1:8000`

### 1) `POST /geocode`
Геокодирование адреса (Nominatim). Возвращает несколько кандидатов.

Пример:
```bash
curl -X POST http://127.0.0.1:8000/geocode \
  -H "Content-Type: application/json" \
  -d "{\"q\":\"Nevsky Prospekt 1, Saint Petersburg\",\"limit\":5}"
```

### 2) `POST /hospitals/nearby`
Поиск больниц в радиусе (в метрах). Считает **прямое** расстояние `dist_m`.

Пример:
```bash
curl -X POST http://127.0.0.1:8000/hospitals/nearby \
  -H "Content-Type: application/json" \
  -d "{\"lon\":30.3158,\"lat\":59.9391,\"radius_m\":3000,\"limit\":50}"
```

### 3) `POST /route/to-hospital`
Маршрут на машине до выбранной больницы по `hospital_id`.

Пример:
```bash
curl -X POST http://127.0.0.1:8000/route/to-hospital \
  -H "Content-Type: application/json" \
  -d "{\"lon\":30.3158,\"lat\":59.9391,\"hospital_id\":1}"
```

### 4) `POST /route/shortest`
Выбирает **кратчайший автомобильный** маршрут среди кандидатов в радиусе:
- сначала выбирает N ближайших по прямой (candidates),
- затем считает маршруты через OSRM и выбирает минимальный по `drive_distance_m`.

Пример:
```bash
curl -X POST http://127.0.0.1:8000/route/shortest \
  -H "Content-Type: application/json" \
  -d "{\"lon\":30.3158,\"lat\":59.9391,\"radius_m\":3000,\"candidates\":10}"
```

---
