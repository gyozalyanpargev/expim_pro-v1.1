from collections import defaultdict, deque
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import date as Date, datetime
from decimal import Decimal, ROUND_HALF_UP
import hashlib
from pathlib import Path
import sqlite3
from typing import Annotated, Literal

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator


BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "management.db"
TEMPLATE_PATH = BASE_DIR / "templates" / "index.html"
CENT = Decimal("0.01")
PAGE_SIZE = 200  # строк таблицы в одном ответе
# Браузер загружает только своё: чужой скрипт на странице не выполнится. Стили и скрипт лежат внутри index.html
PAGE_POLICY = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "object-src 'none'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)
API_DOCS = ("/docs", "/redoc")  # справочник API берёт свои файлы с внешнего сервера
DAYS_BY_DAY = 62  # более длинный период на графике показывается по месяцам
# Сервер работает только на этом компьютере. Чужое имя в Host значит, что страницу открыли через подменённый DNS
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
BACKUPS_KEPT = 10  # сколько копий базы хранить перед сбросом к ТЗ
# Предел суммы одной операции, 100 млрд ₽. С ним итоги не переполняют целые SQLite и остаются точными в JavaScript
MAX_OPERATION_TOTAL = Decimal("100000000000")


def clean_name(value: str) -> str:
    """Убирает лишние пробелы: «  Товар   А » и «Товар А» — один товар."""
    name = " ".join(value.split())
    if not name:
        raise ValueError("Укажите название товара")
    return name


def not_in_future(value: Date) -> Date:
    if value > Date.today():
        raise ValueError("Дата не может быть позже сегодняшней")
    return value


def check_total(qty: int, unit_price: Decimal) -> None:
    if qty * unit_price > MAX_OPERATION_TOTAL:
        raise ValueError("Сумма одной операции не может быть больше 100 млрд ₽")


ProductName = Annotated[str, Field(max_length=100), AfterValidator(clean_name)]
OperationDate = Annotated[Date, AfterValidator(not_in_future)]


class PurchaseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purchase_date: OperationDate
    product_name: ProductName
    qty: int = Field(gt=0, le=100_000)
    unit_cost: Decimal = Field(gt=0, max_digits=10, decimal_places=2)

    @model_validator(mode="after")
    def total_in_limit(self):
        check_total(self.qty, self.unit_cost)
        return self


class SaleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sale_date: OperationDate
    marketplace: Literal["Ozon", "Wildberries"]
    product_name: ProductName
    qty: int = Field(gt=0, le=100_000)
    unit_price: Decimal = Field(gt=0, max_digits=10, decimal_places=2)
    commission: Decimal = Field(default=Decimal("0"), ge=0, max_digits=10, decimal_places=2)
    logistics: Decimal = Field(default=Decimal("0"), ge=0, max_digits=10, decimal_places=2)
    ads: Decimal = Field(default=Decimal("0"), ge=0, max_digits=10, decimal_places=2)

    @model_validator(mode="after")
    def total_in_limit(self):
        check_total(self.qty, self.unit_price)
        return self


class ResetInput(BaseModel):
    """Явное подтверждение: случайный пустой запрос данные не сотрёт."""
    confirm: Literal[True]


class InsufficientStock(ValueError):
    pass


def to_minor(value: Decimal) -> int:
    return int((value.quantize(CENT, rounding=ROUND_HALF_UP) * 100).to_integral_value())


@contextmanager
def connect(db_path: Path):
    """Соединение на одну операцию: успех фиксируется, ошибка откатывается, соединение всегда закрывается."""
    connection = sqlite3.connect(db_path, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def name_key(name: str) -> str:
    """Ключ товара без учёта регистра: «товар а» и «Товар А» — один товар."""
    return name.casefold()


def migrate_product_keys(db: sqlite3.Connection) -> None:
    """Добавляет ключ в базу прежней версии и объединяет товары, которые различались только регистром и пробелами."""
    columns = {row["name"] for row in db.execute("PRAGMA table_info(products)")}
    if "name_key" not in columns:
        db.execute("ALTER TABLE products ADD COLUMN name_key TEXT")
        first = {}
        for row in db.execute("SELECT id, name FROM products ORDER BY id").fetchall():
            name = " ".join(row["name"].split()) or "Без названия"
            key = name_key(name)
            if key not in first:
                first[key] = row["id"]
                continue
            kept = first[key]
            for table in ("purchases", "sales"):
                db.execute(f"UPDATE {table} SET product_id = ? WHERE product_id = ?", (kept, row["id"]))
            db.execute("UPDATE OR IGNORE marketplace_skus SET product_id = ? WHERE product_id = ?", (kept, row["id"]))
            db.execute("DELETE FROM marketplace_skus WHERE product_id = ?", (row["id"],))
            db.execute("DELETE FROM products WHERE id = ?", (row["id"],))
        for row in db.execute("SELECT id, name FROM products").fetchall():
            name = " ".join(row["name"].split()) or "Без названия"
            db.execute("UPDATE products SET name = ?, name_key = ? WHERE id = ?", (name, name_key(name), row["id"]))
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_products_name_key ON products (name_key)")


def initialize_database(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with connect(db_path) as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                name_key TEXT
            );
            CREATE TABLE IF NOT EXISTS marketplace_skus (
                id INTEGER PRIMARY KEY,
                product_id INTEGER NOT NULL REFERENCES products(id),
                marketplace TEXT NOT NULL,
                external_sku TEXT NOT NULL,
                UNIQUE (marketplace, external_sku),
                UNIQUE (product_id, marketplace)
            );
            CREATE TABLE IF NOT EXISTS purchases (
                id INTEGER PRIMARY KEY,
                purchase_date TEXT NOT NULL,
                product_id INTEGER NOT NULL REFERENCES products(id),
                qty INTEGER NOT NULL CHECK (qty > 0),
                unit_cost_cents INTEGER NOT NULL CHECK (unit_cost_cents > 0)
            );
            CREATE TABLE IF NOT EXISTS sales (
                id INTEGER PRIMARY KEY,
                sale_date TEXT NOT NULL,
                marketplace TEXT NOT NULL CHECK (marketplace IN ('Ozon', 'Wildberries')),
                product_id INTEGER NOT NULL REFERENCES products(id),
                qty INTEGER NOT NULL CHECK (qty > 0),
                unit_price_cents INTEGER NOT NULL CHECK (unit_price_cents > 0),
                commission_cents INTEGER NOT NULL DEFAULT 0 CHECK (commission_cents >= 0),
                logistics_cents INTEGER NOT NULL DEFAULT 0 CHECK (logistics_cents >= 0),
                ads_cents INTEGER NOT NULL DEFAULT 0 CHECK (ads_cents >= 0)
            );
            CREATE TABLE IF NOT EXISTS sale_fifo_allocations (
                sale_id INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
                purchase_id INTEGER NOT NULL REFERENCES purchases(id),
                qty INTEGER NOT NULL CHECK (qty > 0),
                unit_cost_cents INTEGER NOT NULL CHECK (unit_cost_cents > 0),
                PRIMARY KEY (sale_id, purchase_id)
            );
            CREATE TABLE IF NOT EXISTS processed_requests (
                request_key TEXT PRIMARY KEY,
                payload_hash TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_allocations_purchase
                ON sale_fifo_allocations (purchase_id);
            CREATE INDEX IF NOT EXISTS idx_purchases_date_product
                ON purchases (purchase_date, product_id);
            CREATE INDEX IF NOT EXISTS idx_sales_date_product
                ON sales (sale_date, product_id);
            """
        )
        migrate_product_keys(db)
        if db.execute("SELECT COUNT(*) FROM products").fetchone()[0]:
            refresh_fifo_allocations(db)
        else:
            fill_assignment_data(db)


def fill_assignment_data(db: sqlite3.Connection) -> None:
    """Товары, поступления и продажи из тестового задания."""
    db.executemany(
        "INSERT INTO products (name, name_key) VALUES (?, ?)",
        [(name, name_key(name)) for name in ("Товар А", "Товар Б")],
    )
    products = {row["name"]: row["id"] for row in db.execute("SELECT id, name FROM products")}
    db.executemany(
        "INSERT INTO marketplace_skus (product_id, marketplace, external_sku) VALUES (?, ?, ?)",
        [
            (products["Товар А"], "Ozon", "DEMO-A-OZON"),
            (products["Товар А"], "Wildberries", "DEMO-A-WB"),
            (products["Товар Б"], "Ozon", "DEMO-B-OZON"),
            (products["Товар Б"], "Wildberries", "DEMO-B-WB"),
        ],
    )
    db.executemany(
        "INSERT INTO purchases (purchase_date, product_id, qty, unit_cost_cents) VALUES (?, ?, ?, ?)",
        [
            ("2026-12-01", products["Товар А"], 1, 80_000),
            ("2026-12-03", products["Товар А"], 3, 100_000),
            ("2026-12-04", products["Товар Б"], 5, 60_000),
        ],
    )
    db.executemany(
        """INSERT INTO sales
            (sale_date, marketplace, product_id, qty, unit_price_cents,
             commission_cents, logistics_cents, ads_cents)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            ("2026-12-05", "Ozon", products["Товар А"], 2, 150_000, 30_000, 10_000, 15_000),
            ("2026-12-06", "Wildberries", products["Товар А"], 1, 150_000, 15_000, 5_000, 10_000),
            ("2026-12-07", "Ozon", products["Товар Б"], 2, 120_000, 24_000, 12_000, 8_000),
        ],
    )
    refresh_fifo_allocations(db)


def backup_dir(db_path: Path) -> Path:
    return db_path.parent / "backups"


def reset_to_assignment(db_path: Path) -> Path:
    """Возвращает данные ТЗ. Прежняя база сохраняется новой копией в data/backups, старые копии не перезаписываются."""
    folder = backup_dir(db_path)
    folder.mkdir(parents=True, exist_ok=True)
    with connect(db_path) as db:
        db.execute("BEGIN IMMEDIATE")  # копия и сброс под одной блокировкой: запись между ними не потеряется
        target = folder / f"{db_path.stem}-{datetime.now():%Y%m%d-%H%M%S-%f}.db"
        # Копию читает отдельное соединение: блокировка записи не мешает чтению, а своё соединение с открытой записью копировать нельзя
        with closing(sqlite3.connect(db_path)) as source, closing(sqlite3.connect(target)) as backup:
            source.backup(backup)
        for old in sorted(folder.glob(f"{db_path.stem}-*.db"))[:-BACKUPS_KEPT]:
            old.unlink()
        for table in ("sale_fifo_allocations", "sales", "purchases", "marketplace_skus", "products", "processed_requests"):
            db.execute(f"DELETE FROM {table}")
        fill_assignment_data(db)
    return target


def calculate_fifo(db: sqlite3.Connection, product_id: int) -> list[tuple[int, int, int, int]]:
    """Раскладывает продажи товара по партиям в порядке дат: (продажа, партия, штук, цена партии)."""
    events = [
        (row["purchase_date"], 0, row["id"], row)
        for row in db.execute("SELECT * FROM purchases WHERE product_id = ?", (product_id,))
    ]
    events += [
        (row["sale_date"], 1, row["id"], row)
        for row in db.execute("SELECT * FROM sales WHERE product_id = ?", (product_id,))
    ]
    events.sort(key=lambda event: event[:3])  # в один день приход раньше продажи

    lots = deque()  # [партия, остаток, цена]
    allocations = []
    for event_date, is_sale, event_id, row in events:
        if not is_sale:
            lots.append([event_id, row["qty"], row["unit_cost_cents"]])
            continue
        remaining = row["qty"]
        while remaining:
            if not lots:
                name = db.execute("SELECT name FROM products WHERE id = ?", (product_id,)).fetchone()["name"]
                day = Date.fromisoformat(event_date).strftime("%d.%m.%Y")
                raise InsufficientStock(
                    f"Недостаточно остатка: продаже «{name}» от {day} не хватает {remaining} шт. Операция не сохранена."
                )
            lot = lots[0]
            taken = min(remaining, lot[1])
            allocations.append((event_id, lot[0], taken, lot[2]))
            remaining -= taken
            lot[1] -= taken
            if not lot[1]:
                lots.popleft()
    return allocations


def refresh_fifo_allocations(db: sqlite3.Connection, product_ids: set[int] | None = None) -> None:
    """Пересчитывает FIFO только у затронутых товаров. Без списка — у всех."""
    if product_ids is None:
        product_ids = {row["id"] for row in db.execute("SELECT id FROM products")}
    for product_id in product_ids:
        allocations = calculate_fifo(db, product_id)
        db.execute(
            "DELETE FROM sale_fifo_allocations WHERE sale_id IN (SELECT id FROM sales WHERE product_id = ?)"
            " OR purchase_id IN (SELECT id FROM purchases WHERE product_id = ?)",
            (product_id, product_id),
        )
        db.executemany(
            "INSERT INTO sale_fifo_allocations (sale_id, purchase_id, qty, unit_cost_cents) VALUES (?, ?, ?, ?)",
            allocations,
        )


# Финансы каждой продажи периода. Себестоимость сложена заранее, чтобы JOIN не задваивал суммы.
SALES_IN_PERIOD = """
    WITH cogs AS (
        SELECT sale_id, SUM(qty * unit_cost_cents) AS cogs_cents FROM sale_fifo_allocations GROUP BY sale_id
    ),
    f AS (
        SELECT s.*, p.name AS product_name, s.qty * s.unit_price_cents AS revenue_cents, cogs.cogs_cents,
               s.commission_cents + s.logistics_cents + s.ads_cents AS expenses_cents
        FROM sales s
        JOIN products p ON p.id = s.product_id
        JOIN cogs ON cogs.sale_id = s.id
        WHERE (:date_from IS NULL OR s.sale_date >= :date_from) AND (:date_to IS NULL OR s.sale_date <= :date_to)
    )
"""
SUMS = """
    COUNT(*) AS sales_count, COALESCE(SUM(qty), 0) AS qty,
    COALESCE(SUM(revenue_cents), 0) AS revenue_cents, COALESCE(SUM(cogs_cents), 0) AS cogs_cents,
    COALESCE(SUM(commission_cents), 0) AS commission_cents, COALESCE(SUM(logistics_cents), 0) AS logistics_cents,
    COALESCE(SUM(ads_cents), 0) AS ads_cents, COALESCE(SUM(expenses_cents), 0) AS expenses_cents,
    COALESCE(SUM(revenue_cents - cogs_cents - expenses_cents), 0) AS profit_cents
"""


def margin_percent(profit_cents: int, revenue_cents: int) -> float:
    """Маржа в процентах. Считается в Decimal: 0,005% округляется до 0,01%, как в бухгалтерии."""
    if not revenue_cents:
        return 0.0
    return float((Decimal(profit_cents) * 100 / Decimal(revenue_cents)).quantize(CENT, rounding=ROUND_HALF_UP))


def with_margin(row: sqlite3.Row) -> dict:
    item = dict(row)
    item["margin_percent"] = margin_percent(item["profit_cents"], item["revenue_cents"])
    return item


def period(date_from: Date | None, date_to: Date | None) -> dict:
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="Начало периода позже его окончания. Поменяйте даты местами.")
    return {
        "date_from": date_from.isoformat() if date_from else None,
        "date_to": date_to.isoformat() if date_to else None,
    }


def list_sales(db: sqlite3.Connection, dates: dict, offset: int = 0) -> list[dict]:
    rows = db.execute(
        SALES_IN_PERIOD
        + "SELECT *, revenue_cents - cogs_cents - expenses_cents AS profit_cents FROM f"
        " ORDER BY sale_date DESC, id DESC LIMIT :limit OFFSET :offset",
        {**dates, "limit": PAGE_SIZE, "offset": offset},
    ).fetchall()
    allocations = defaultdict(list)
    marks = ",".join("?" * len(rows))
    for row in db.execute(
        f"""SELECT a.*, p.purchase_date FROM sale_fifo_allocations a JOIN purchases p ON p.id = a.purchase_id
            WHERE a.sale_id IN ({marks}) ORDER BY p.purchase_date, p.id""",
        [row["id"] for row in rows],
    ):
        allocations[row["sale_id"]].append(
            {
                "purchase_id": row["purchase_id"],
                "purchase_date": row["purchase_date"],
                "qty": row["qty"],
                "unit_cost_cents": row["unit_cost_cents"],
                "total_cost_cents": row["qty"] * row["unit_cost_cents"],
            }
        )
    fields = (
        "id", "product_name", "marketplace", "qty", "unit_price_cents", "revenue_cents", "commission_cents",
        "logistics_cents", "ads_cents", "expenses_cents", "cogs_cents", "profit_cents",
    )
    return [
        {"date": row["sale_date"], **{key: row[key] for key in fields}, "allocations": allocations[row["id"]]}
        for row in rows
    ]


def list_purchases(db: sqlite3.Connection, dates: dict, offset: int = 0) -> list[dict]:
    return [
        dict(row)
        for row in db.execute(
            """SELECT p.id, p.purchase_date AS date, pr.name AS product_name, p.qty, p.unit_cost_cents,
                      p.qty * p.unit_cost_cents AS total_cost_cents
               FROM purchases p JOIN products pr ON pr.id = p.product_id
               WHERE (:date_from IS NULL OR p.purchase_date >= :date_from)
                 AND (:date_to IS NULL OR p.purchase_date <= :date_to)
               ORDER BY p.purchase_date DESC, p.id DESC LIMIT :limit OFFSET :offset""",
            {**dates, "limit": PAGE_SIZE, "offset": offset},
        )
    ]


def open_lots(db: sqlite3.Connection, date_to: str | None) -> list[dict]:
    """Партии, которые ещё не списаны на конец дня date_to."""
    return [
        dict(row)
        for row in db.execute(
            """WITH used AS (
                   SELECT a.purchase_id, SUM(a.qty) AS qty
                   FROM sale_fifo_allocations a JOIN sales s ON s.id = a.sale_id
                   WHERE :date_to IS NULL OR s.sale_date <= :date_to
                   GROUP BY a.purchase_id
               )
               SELECT p.product_id, pr.name AS product_name, p.id AS purchase_id, p.unit_cost_cents,
                      p.qty - COALESCE(used.qty, 0) AS qty,
                      (p.qty - COALESCE(used.qty, 0)) * p.unit_cost_cents AS value_cents
               FROM purchases p JOIN products pr ON pr.id = p.product_id
               LEFT JOIN used ON used.purchase_id = p.id
               WHERE (:date_to IS NULL OR p.purchase_date <= :date_to) AND p.qty > COALESCE(used.qty, 0)
               ORDER BY pr.name, p.purchase_date, p.id""",
            {"date_to": date_to},
        )
    ]


def operation_bounds(db: sqlite3.Connection) -> tuple[str | None, str | None]:
    row = db.execute(
        """SELECT MIN(event_date), MAX(event_date) FROM (
            SELECT purchase_date AS event_date FROM purchases
            UNION ALL SELECT sale_date AS event_date FROM sales
        )"""
    ).fetchone()
    return row[0], row[1]


def build_dashboard(db: sqlite3.Connection, dates: dict) -> dict:
    totals = with_margin(db.execute(f"{SALES_IN_PERIOD} SELECT {SUMS} FROM f", dates).fetchone())
    products = db.execute(
        f"{SALES_IN_PERIOD} SELECT product_name AS name, {SUMS} FROM f GROUP BY product_name"
        " ORDER BY profit_cents DESC, name", dates
    ).fetchall()
    marketplaces = db.execute(
        f"{SALES_IN_PERIOD} SELECT marketplace AS name, {SUMS} FROM f GROUP BY marketplace"
        " ORDER BY revenue_cents DESC, name", dates
    ).fetchall()

    days = db.execute(f"{SALES_IN_PERIOD} SELECT MIN(sale_date), MAX(sale_date) FROM f", dates).fetchone()
    by_day = not days[0] or (Date.fromisoformat(days[1]) - Date.fromisoformat(days[0])).days < DAYS_BY_DAY
    timeline = db.execute(
        f"{SALES_IN_PERIOD} SELECT substr(sale_date, 1, {10 if by_day else 7}) AS date, SUM(revenue_cents) AS revenue_cents,"
        " SUM(revenue_cents - cogs_cents - expenses_cents) AS profit_cents FROM f GROUP BY 1 ORDER BY 1", dates
    ).fetchall()

    lots = open_lots(db, dates["date_to"])
    stock = {}
    for lot in lots:
        item = stock.setdefault(lot["product_name"], {"product_name": lot["product_name"], "qty": 0, "value_cents": 0, "lots": 0})
        item["qty"] += lot["qty"]
        item["value_cents"] += lot["value_cents"]
        item["lots"] += 1

    # Сколько можно продать сейчас: не зависит от выбранного периода
    available = defaultdict(int)
    for lot in open_lots(db, None) if dates["date_to"] else lots:
        available[lot["product_id"]] += lot["qty"]
    purchases = db.execute(
        """SELECT COUNT(*) AS count, COALESCE(SUM(qty), 0) AS qty, COALESCE(SUM(qty * unit_cost_cents), 0) AS cost_cents
           FROM purchases WHERE (:date_from IS NULL OR purchase_date >= :date_from)
             AND (:date_to IS NULL OR purchase_date <= :date_to)""", dates
    ).fetchone()
    earliest, latest = operation_bounds(db)
    return {
        "totals": totals,
        "products": [with_margin(row) for row in products],
        "marketplaces": [with_margin(row) for row in marketplaces],
        "timeline": {"by": "day" if by_day else "month", "points": [dict(row) for row in timeline]},
        "stock": list(stock.values()),
        "stock_qty": sum(lot["qty"] for lot in lots),
        "stock_value_cents": sum(lot["value_cents"] for lot in lots),
        "stock_lots_count": len(lots),
        "sales": list_sales(db, dates),
        "purchases": list_purchases(db, dates),
        "purchases_total": dict(purchases),
        "products_catalog": [
            {"id": row["id"], "name": row["name"], "available": available[row["id"]]}
            for row in db.execute("SELECT id, name FROM products ORDER BY name")
        ],
        "range": {"from": dates["date_from"] or earliest, "to": dates["date_to"] or latest},
    }


FIELD_NAMES = {
    "purchase_date": "Дата", "sale_date": "Дата", "date_from": "С даты", "date_to": "По дату", "product_name": "Товар",
    "marketplace": "Площадка", "qty": "Количество", "unit_cost": "Цена закупки", "unit_price": "Цена",
    "commission": "Комиссия", "logistics": "Логистика", "ads": "Реклама",
}


def explain(error: dict) -> str:
    """Ошибка проверки одной понятной фразой."""
    field = FIELD_NAMES.get(str(error["loc"][-1]), "")
    kind, limits = error["type"], error.get("ctx", {})
    if kind == "value_error":
        return str(limits.get("error", error["msg"]))
    if kind == "missing":
        text = "заполните поле"
    elif kind == "greater_than":
        text = f"должно быть больше {limits['gt']}"
    elif kind == "greater_than_equal":
        text = "не может быть меньше нуля"
    elif kind == "less_than_equal":
        text = f"не больше {limits['le']}"
    elif kind == "string_too_long":
        text = f"не длиннее {limits['max_length']} символов"
    elif kind in ("decimal_max_digits", "decimal_whole_digits"):
        text = "не больше 99 999 999,99"
    elif kind == "decimal_max_places":
        text = "не больше двух знаков после запятой"
    elif kind.startswith(("decimal", "int")):
        text = "введите целое число" if field == "Количество" else "введите число"
    else:
        text = "проверьте значение"
    return f"{field}: {text}" if field else "Проверьте введённые данные"


def product_id_for(db: sqlite3.Connection, name: str, create: bool) -> int:
    if create:
        db.execute("INSERT INTO products (name, name_key) VALUES (?, ?) ON CONFLICT(name_key) DO NOTHING", (name, name_key(name)))
    row = db.execute("SELECT id FROM products WHERE name_key = ?", (name_key(name),)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Сначала добавьте поступление этого товара")
    return row["id"]


def purchase_values(db: sqlite3.Connection, data: PurchaseInput) -> dict:
    return {
        "purchase_date": data.purchase_date.isoformat(),
        "product_id": product_id_for(db, data.product_name, create=True),
        "qty": data.qty,
        "unit_cost_cents": to_minor(data.unit_cost),
    }


def sale_values(db: sqlite3.Connection, data: SaleInput) -> dict:
    return {
        "sale_date": data.sale_date.isoformat(),
        "marketplace": data.marketplace,
        "product_id": product_id_for(db, data.product_name, create=False),
        "qty": data.qty,
        "unit_price_cents": to_minor(data.unit_price),
        "commission_cents": to_minor(data.commission),
        "logistics_cents": to_minor(data.logistics),
        "ads_cents": to_minor(data.ads),
    }


def is_repeat(db: sqlite3.Connection, key: str | None, data: BaseModel) -> bool:
    """Повтор уже выполненного запроса (двойной щелчок, обрыв связи) второй раз не записывается."""
    if not key:
        return False
    payload_hash = hashlib.sha256(f"{type(data).__name__}{data.model_dump_json()}".encode()).hexdigest()
    row = db.execute("SELECT payload_hash FROM processed_requests WHERE request_key = ?", (key,)).fetchone()
    if row is None:
        db.execute("INSERT INTO processed_requests (request_key, payload_hash) VALUES (?, ?)", (key, payload_hash))
        return False
    if row["payload_hash"] != payload_hash:
        raise HTTPException(status_code=409, detail="Этот запрос уже выполнен с другими данными. Откройте форму заново.")
    return True


def save_operation(db: sqlite3.Connection, table: str, values: dict, operation_id: int | None = None) -> None:
    """Добавляет или исправляет строку и пересчитывает FIFO затронутых товаров. table — только имя из кода."""
    touched = {values["product_id"]}
    if operation_id is None:
        marks = ", ".join("?" * len(values))
        db.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({marks})", list(values.values()))
    else:
        touched.add(existing_product(db, table, operation_id))
        fields = ", ".join(f"{column} = ?" for column in values)
        db.execute(f"UPDATE {table} SET {fields} WHERE id = ?", [*values.values(), operation_id])
    refresh_fifo_allocations(db, touched)


def existing_product(db: sqlite3.Connection, table: str, operation_id: int) -> int:
    row = db.execute(f"SELECT product_id FROM {table} WHERE id = ?", (operation_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Операция не найдена: возможно, её уже удалили")
    return row["product_id"]


def delete_operation(db: sqlite3.Connection, table: str, operation_id: int) -> None:
    product_id = existing_product(db, table, operation_id)
    column = "sale_id" if table == "sales" else "purchase_id"
    db.execute(f"DELETE FROM sale_fifo_allocations WHERE {column} = ?", (operation_id,))
    db.execute(f"DELETE FROM {table} WHERE id = ?", (operation_id,))
    refresh_fifo_allocations(db, {product_id})


def create_app(db_path: Path = DEFAULT_DB_PATH, allowed_hosts: tuple[str, ...] = LOCAL_HOSTS) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI):
        initialize_database(db_path)
        yield

    application = FastAPI(title="EXPIM Management", lifespan=lifespan)
    application.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

    @application.middleware("http")
    async def protect_write_routes(request, call_next):
        if request.url.hostname not in allowed_hosts:
            # Защита от DNS rebinding: чужой домен, указывающий на 127.0.0.1, не получит ни чтения, ни записи
            return JSONResponse(status_code=400, content={"detail": "Откройте программу по адресу http://127.0.0.1:8002"})
        origin = request.headers.get("origin")
        expected_origin = f"{request.url.scheme}://{request.url.netloc}"
        foreign = (origin is not None and origin != expected_origin) or request.headers.get("sec-fetch-site") == "cross-site"
        if foreign and request.method not in ("GET", "HEAD", "OPTIONS"):
            response = JSONResponse(status_code=403, content={"detail": "Запрос с чужого сайта отклонён"})
        else:
            response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        if not request.url.path.startswith(API_DOCS):
            response.headers.setdefault("Content-Security-Policy", PAGE_POLICY)
        return response

    @application.exception_handler(RequestValidationError)
    async def validation_failed(_, error: RequestValidationError):
        messages = dict.fromkeys(explain(item) for item in error.errors())
        return JSONResponse(status_code=422, content={"detail": ". ".join(messages)})

    @application.exception_handler(InsufficientStock)
    async def stock_failed(_, error: InsufficientStock):
        return JSONResponse(status_code=409, content={"detail": str(error)})

    @application.exception_handler(sqlite3.OperationalError)
    async def database_failed(_, error: sqlite3.OperationalError):
        return JSONResponse(status_code=503, content={"detail": "База данных сейчас занята или недоступна. Повторите через несколько секунд."})

    @application.get("/", response_class=HTMLResponse)
    def index():
        return TEMPLATE_PATH.read_text(encoding="utf-8")

    @application.get("/api/dashboard")
    def dashboard(date_from: Date | None = None, date_to: Date | None = None):
        dates = period(date_from, date_to)
        with connect(db_path) as db:
            return build_dashboard(db, dates)

    @application.get("/api/sales")
    def more_sales(date_from: Date | None = None, date_to: Date | None = None, offset: int = Query(default=0, ge=0)):
        dates = period(date_from, date_to)
        with connect(db_path) as db:
            return list_sales(db, dates, offset)

    @application.get("/api/purchases")
    def more_purchases(date_from: Date | None = None, date_to: Date | None = None, offset: int = Query(default=0, ge=0)):
        dates = period(date_from, date_to)
        with connect(db_path) as db:
            return list_purchases(db, dates, offset)

    @application.post("/api/purchases", status_code=201)
    def add_purchase(payload: PurchaseInput, idempotency_key: str | None = Header(default=None, max_length=100)):
        with connect(db_path) as db:
            db.execute("BEGIN IMMEDIATE")
            if not is_repeat(db, idempotency_key, payload):
                save_operation(db, "purchases", purchase_values(db, payload))
        return {"message": "Поступление добавлено, FIFO пересчитан"}

    @application.put("/api/purchases/{operation_id}")
    def edit_purchase(operation_id: int, payload: PurchaseInput):
        with connect(db_path) as db:
            db.execute("BEGIN IMMEDIATE")
            save_operation(db, "purchases", purchase_values(db, payload), operation_id)
        return {"message": "Поступление исправлено, FIFO пересчитан"}

    @application.delete("/api/purchases/{operation_id}")
    def remove_purchase(operation_id: int):
        with connect(db_path) as db:
            db.execute("BEGIN IMMEDIATE")
            delete_operation(db, "purchases", operation_id)
        return {"message": "Поступление удалено, FIFO пересчитан"}

    @application.post("/api/sales", status_code=201)
    def add_sale(payload: SaleInput, idempotency_key: str | None = Header(default=None, max_length=100)):
        with connect(db_path) as db:
            db.execute("BEGIN IMMEDIATE")
            if not is_repeat(db, idempotency_key, payload):
                save_operation(db, "sales", sale_values(db, payload))
        return {"message": "Продажа добавлена, FIFO пересчитан"}

    @application.put("/api/sales/{operation_id}")
    def edit_sale(operation_id: int, payload: SaleInput):
        with connect(db_path) as db:
            db.execute("BEGIN IMMEDIATE")
            save_operation(db, "sales", sale_values(db, payload), operation_id)
        return {"message": "Продажа исправлена, FIFO пересчитан"}

    @application.delete("/api/sales/{operation_id}")
    def remove_sale(operation_id: int):
        with connect(db_path) as db:
            db.execute("BEGIN IMMEDIATE")
            delete_operation(db, "sales", operation_id)
        return {"message": "Продажа удалена, FIFO пересчитан"}

    @application.post("/api/reset")
    def reset(payload: ResetInput):
        copy = reset_to_assignment(db_path)
        return {"message": f"Данные возвращены к заданию. Прежние данные сохранены в data/backups/{copy.name}"}

    return application


app = create_app()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=8002, reload=True, app_dir=str(BASE_DIR))
