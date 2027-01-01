from pathlib import Path
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

LOCAL = "http://127.0.0.1:8002"  # адрес, по которому программу открывает пользователь


def local_client(db_path: Path) -> TestClient:
    return TestClient(create_app(db_path), base_url=LOCAL)


@pytest.fixture
def client(tmp_path: Path):
    with local_client(tmp_path / "test.db") as test_client:
        yield test_client


def test_seeded_dashboard_matches_assignment_math(client: TestClient):
    response = client.get("/api/dashboard")

    assert response.status_code == 200
    data = response.json()
    assert data["totals"]["revenue_cents"] == 690_000
    assert data["totals"]["cogs_cents"] == 400_000
    assert data["totals"]["expenses_cents"] == 129_000
    assert data["totals"]["profit_cents"] == 161_000
    assert data["totals"]["margin_percent"] == 23.33
    assert data["stock_qty"] == 4
    assert data["stock_value_cents"] == 280_000
    assert len(data["purchases"]) == 3
    assert sum(item["total_cost_cents"] for item in data["purchases"]) == 680_000
    first_sale = next(sale for sale in data["sales"] if sale["date"] == "2026-12-05")
    assert first_sale["cogs_cents"] == 180_000
    assert [(item["qty"], item["unit_cost_cents"]) for item in first_sale["allocations"]] == [
        (1, 80_000),
        (1, 100_000),
    ]


def test_backdated_purchase_recalculates_fifo_allocations(client: TestClient):
    response = client.post(
        "/api/purchases",
        json={
            "purchase_date": "2026-12-02",
            "product_name": "Товар А",
            "qty": 1,
            "unit_cost": 500,
        },
    )

    assert response.status_code == 201
    data = client.get("/api/dashboard").json()
    first_sale = next(sale for sale in data["sales"] if sale["date"] == "2026-12-05")
    assert first_sale["cogs_cents"] == 130_000
    assert [item["unit_cost_cents"] for item in first_sale["allocations"]] == [80_000, 50_000]
    assert data["totals"]["profit_cents"] == 211_000


def test_sale_over_stock_is_rejected_without_changing_report(client: TestClient):
    before = client.get("/api/dashboard").json()["totals"]
    response = client.post(
        "/api/sales",
        json={
            "sale_date": "2026-12-08",
            "marketplace": "Ozon",
            "product_name": "Товар А",
            "qty": 99,
            "unit_price": 100,
        },
    )

    assert response.status_code == 409
    assert "Недостаточно" in response.json()["detail"]
    assert client.get("/api/dashboard").json()["totals"] == before


def test_date_filter_changes_sales_totals_and_stock_snapshot(client: TestClient):
    response = client.get("/api/dashboard?date_from=2026-12-06&date_to=2026-12-07")

    assert response.status_code == 200
    data = response.json()
    assert data["totals"]["revenue_cents"] == 390_000
    assert data["totals"]["cogs_cents"] == 220_000
    assert data["totals"]["expenses_cents"] == 74_000
    assert data["totals"]["profit_cents"] == 96_000
    assert data["stock_value_cents"] == 280_000


def test_dashboard_has_two_accessible_screen_tabs(client: TestClient):
    response = client.get("/")

    assert response.status_code == 200
    assert response.text.count(' role="tab"') == 2
    for screen in ("overview", "operations"):
        assert f'id="tab-{screen}" role="tab" aria-controls="screen-{screen}"' in response.text
        assert f'id="screen-{screen}" role="tabpanel" aria-labelledby="tab-{screen}"' in response.text
    assert 'id="screen-operations" role="tabpanel" aria-labelledby="tab-operations" tabindex="0" hidden' in response.text


def test_write_endpoints_reject_cross_origin_requests(client: TestClient):
    response = client.post(
        "/api/purchases",
        json={
            "purchase_date": "2026-12-08",
            "product_name": "Товар А",
            "qty": 1,
            "unit_cost": 500,
        },
        headers={"Origin": "https://attacker.example"},
    )

    assert response.status_code == 403


def test_sql_report_groups_financials_without_duplicate_costs(tmp_path: Path):
    db_path = tmp_path / "report.db"
    with local_client(db_path):
        query = (Path(__file__).parents[1] / "sql" / "analytics-report.sql").read_text(encoding="utf-8")
        with sqlite3.connect(db_path) as db:
            rows = db.execute(query, {"date_from": None, "date_to": None}).fetchall()

    report = {(row[0], row[1]): row for row in rows}
    assert report[("Товар А", "Ozon")][4:10] == (300_000, 180_000, 30_000, 10_000, 15_000, 65_000)
    assert report[("Товар А", "Wildberries")][4:10] == (150_000, 100_000, 15_000, 5_000, 10_000, 20_000)
    assert sum(row[9] for row in rows) == 161_000


# --- ошибки, найденные при проверке ---------------------------------------


def purchase(**changes) -> dict:
    return {"purchase_date": "2026-12-02", "product_name": "Товар А", "qty": 1, "unit_cost": 500, **changes}


def sale(**changes) -> dict:
    return {"sale_date": "2026-12-08", "marketplace": "Ozon", "product_name": "Товар Б", "qty": 1, "unit_price": 1200, **changes}


def dashboard(client: TestClient, query: str = "") -> dict:
    return client.get(f"/api/dashboard{query}").json()


def test_repeated_request_is_saved_once(client: TestClient):
    key = {"Idempotency-Key": "one-click"}
    assert [client.post("/api/sales", json=sale(), headers=key).status_code for _ in range(2)] == [201, 201]
    assert dashboard(client)["totals"]["sales_count"] == 4

    changed = client.post("/api/sales", json=sale(qty=2), headers=key)
    assert changed.status_code == 409
    assert dashboard(client)["totals"]["sales_count"] == 4


def test_rejected_request_can_be_corrected_with_the_same_key(client: TestClient):
    key = {"Idempotency-Key": "one-form"}
    assert client.post("/api/sales", json=sale(qty=99), headers=key).status_code == 409
    assert client.post("/api/sales", json=sale(qty=1), headers=key).status_code == 201


def test_product_name_ignores_case_and_extra_spaces(client: TestClient):
    assert client.post("/api/purchases", json=purchase(product_name="  товар   а ")).status_code == 201
    assert client.post("/api/sales", json=sale(product_name="ТОВАР А")).status_code == 201
    assert [item["name"] for item in dashboard(client)["products_catalog"]] == ["Товар А", "Товар Б"]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"product_name": "   "}, "Укажите название товара"),
        ({"purchase_date": "2999-01-01"}, "Дата не может быть позже сегодняшней"),
        ({"qty": 0}, "Количество: должно быть больше 0"),
        ({"qty": 1.5}, "Количество: введите целое число"),
        ({"unit_cost": "abc"}, "Цена закупки: введите число"),
        ({"unit_cost": 1.555}, "Цена закупки: не больше двух знаков после запятой"),
        ({"purchase_date": ""}, "Дата: проверьте значение"),
    ],
)
def test_wrong_input_gets_one_readable_message(client: TestClient, changes: dict, message: str):
    response = client.post("/api/purchases", json=purchase(**changes))
    assert response.status_code == 422
    assert response.json()["detail"] == message


def test_reversed_period_is_explained(client: TestClient):
    response = client.get("/api/dashboard?date_from=2026-12-09&date_to=2026-12-01")
    assert response.status_code == 422
    assert "Начало периода позже" in response.json()["detail"]


def test_edit_and_delete_recalculate_fifo(client: TestClient):
    first = next(item for item in dashboard(client)["sales"] if item["date"] == "2026-12-05")
    edited = {"sale_date": "2026-12-05", "marketplace": "Ozon", "product_name": "Товар А", "qty": 1, "unit_price": 1500}
    assert client.put(f"/api/sales/{first['id']}", json=edited).status_code == 200
    data = dashboard(client)
    assert next(item for item in data["sales"] if item["id"] == first["id"])["cogs_cents"] == 80_000
    assert data["stock_qty"] == 5

    assert client.delete(f"/api/sales/{first['id']}").status_code == 200
    data = dashboard(client)
    assert data["totals"]["sales_count"] == 2
    assert data["stock_qty"] == 6
    # Теперь самую раннюю партию (800 ₽) списывает продажа Wildberries
    assert next(item for item in data["sales"] if item["marketplace"] == "Wildberries")["cogs_cents"] == 80_000
    assert client.delete(f"/api/sales/{first['id']}").status_code == 404


def test_sale_can_be_moved_to_another_product(client: TestClient):
    first = next(item for item in dashboard(client)["sales"] if item["date"] == "2026-12-05")
    moved = {"sale_date": "2026-12-05", "marketplace": "Ozon", "product_name": "Товар Б", "qty": 2, "unit_price": 1500}
    assert client.put(f"/api/sales/{first['id']}", json=moved).status_code == 200
    data = dashboard(client)
    assert {item["product_name"]: item["qty"] for item in data["stock"]} == {"Товар А": 3, "Товар Б": 1}
    assert next(item for item in data["sales"] if item["id"] == first["id"])["cogs_cents"] == 120_000


def test_purchase_needed_by_sales_cannot_be_removed(client: TestClient):
    before = dashboard(client)
    batch = next(item for item in before["purchases"] if item["product_name"] == "Товар Б")
    assert client.delete(f"/api/purchases/{batch['id']}").status_code == 409
    assert client.put(f"/api/purchases/{batch['id']}", json=purchase(product_name="Товар Б", qty=1)).status_code == 409
    assert dashboard(client) == before


def test_backdated_sale_error_names_the_sale_that_would_fail(client: TestClient):
    response = client.post("/api/sales", json=sale(product_name="Товар А", sale_date="2026-12-04", qty=2))
    assert response.status_code == 409
    assert "«Товар А» от 06.12.2026 не хватает 1 шт." in response.json()["detail"]


def test_stock_on_date_ignores_later_operations(client: TestClient):
    data = dashboard(client, "?date_to=2026-12-05")
    assert {item["product_name"]: (item["qty"], item["value_cents"]) for item in data["stock"]} == {
        "Товар А": (2, 200_000),
        "Товар Б": (5, 300_000),
    }
    # В форме продажи — сколько есть сейчас, а не на дату фильтра
    assert {item["name"]: item["available"] for item in data["products_catalog"]} == {"Товар А": 1, "Товар Б": 3}


def test_long_lists_come_in_pages(tmp_path: Path):
    db_path = tmp_path / "big.db"
    with local_client(db_path):
        pass
    with sqlite3.connect(db_path) as db:
        db.execute("INSERT INTO purchases (purchase_date, product_id, qty, unit_cost_cents) VALUES ('2026-01-01', 1, 500, 100)")
        db.executemany(
            "INSERT INTO sales (sale_date, marketplace, product_id, qty, unit_price_cents) VALUES (?, 'Ozon', 1, 1, 200)",
            [("2026-02-01",)] * 250,
        )
    with local_client(db_path) as client:
        data = dashboard(client)
        rest = client.get("/api/sales?offset=200").json()
    assert (data["totals"]["sales_count"], len(data["sales"]), len(rest)) == (253, 200, 53)
    assert len({item["id"] for item in data["sales"] + rest}) == 253
    assert data["timeline"]["by"] == "month"
    assert sum(point["profit_cents"] for point in data["timeline"]["points"]) == data["totals"]["profit_cents"]


def test_previous_version_database_is_upgraded(tmp_path: Path):
    db_path = tmp_path / "old.db"
    with sqlite3.connect(db_path) as db:
        db.executescript(
            """
            CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
            INSERT INTO products VALUES (1, 'Товар А'), (2, 'товар а'), (3, '');
            CREATE TABLE purchases (id INTEGER PRIMARY KEY, purchase_date TEXT NOT NULL, product_id INTEGER NOT NULL
                REFERENCES products(id), qty INTEGER NOT NULL, unit_cost_cents INTEGER NOT NULL);
            INSERT INTO purchases VALUES (1, '2026-12-01', 1, 2, 100), (2, '2026-12-02', 2, 3, 200), (3, '2026-12-02', 3, 1, 50);
            """
        )
    for _ in range(2):  # второй запуск ничего не меняет
        with local_client(db_path) as client:
            stock = {item["product_name"]: item["qty"] for item in dashboard(client)["stock"]}
        assert stock == {"Товар А": 5, "Без названия": 1}


def test_cross_origin_edit_and_delete_are_rejected(client: TestClient):
    foreign = {"Origin": "https://attacker.example"}
    assert client.delete("/api/sales/1", headers=foreign).status_code == 403
    assert client.put("/api/sales/1", json=sale(), headers=foreign).status_code == 403


def test_reset_returns_assignment_data_and_keeps_a_copy(tmp_path: Path):
    db_path = tmp_path / "test.db"
    with local_client(db_path) as client:
        original = dashboard(client)
        client.post("/api/purchases", json=purchase(product_name="Плед", qty=7))
        client.post("/api/sales", json=sale(), headers={"Idempotency-Key": "again"})
        changed = dashboard(client)

        assert client.post("/api/reset").status_code == 422
        assert client.post("/api/reset", json={"confirm": False}).status_code == 422
        assert client.post("/api/reset", json={"confirm": True}, headers={"Origin": "https://attacker.example"}).status_code == 403
        assert dashboard(client) == changed

        assert client.post("/api/reset", json={"confirm": True}).status_code == 200
        assert dashboard(client) == original
        assert client.post("/api/sales", json=sale(), headers={"Idempotency-Key": "again"}).status_code == 201
        assert dashboard(client)["totals"]["sales_count"] == 4

    copies = sorted((tmp_path / "backups").glob("test-*.db"))
    assert len(copies) == 1
    with local_client(copies[0]) as client:
        assert dashboard(client) == changed


def test_second_reset_keeps_the_first_copy(tmp_path: Path):
    db_path = tmp_path / "test.db"
    with local_client(db_path) as client:
        client.post("/api/purchases", json=purchase(product_name="Плед", qty=7))
        mine = dashboard(client)
        for _ in range(2):
            assert client.post("/api/reset", json={"confirm": True}).status_code == 200
    copies = sorted((tmp_path / "backups").glob("test-*.db"))
    assert len(copies) == 2
    with local_client(copies[0]) as client:
        assert dashboard(client) == mine


def test_old_copies_are_removed_after_ten(tmp_path: Path):
    db_path = tmp_path / "test.db"
    with local_client(db_path) as client:
        for _ in range(12):
            assert client.post("/api/reset", json={"confirm": True}).status_code == 200
    assert len(list((tmp_path / "backups").glob("test-*.db"))) == 10


def test_margin_is_rounded_half_up():
    from app.main import margin_percent

    assert margin_percent(1, 20_000) == 0.01  # ровно 0,005%
    assert margin_percent(-100_000, 10_000) == -1000.0
    assert margin_percent(-5_000, 0) == 0.0
    assert margin_percent(161_000, 690_000) == 23.33


def test_prices_with_kopecks_stay_exact(client: TestClient):
    day = "2026-12-08"
    assert client.post("/api/purchases", json=purchase(purchase_date=day, product_name="Точный", qty=3, unit_cost="19.99")).status_code == 201
    assert client.post("/api/sales", json=sale(product_name="Точный", qty=3, unit_price=100.3, commission="0.07")).status_code == 201
    totals = dashboard(client, f"?date_from={day}&date_to={day}")["totals"]
    assert (totals["revenue_cents"], totals["cogs_cents"], totals["expenses_cents"], totals["profit_cents"]) == (30_090, 5_997, 7, 24_086)


def test_sql_report_matches_the_api_for_a_period(tmp_path: Path):
    db_path = tmp_path / "period.db"
    dates = {"date_from": "2026-12-06", "date_to": "2026-12-07"}
    with local_client(db_path) as client:
        expected = client.get("/api/dashboard", params=dates).json()["totals"]["profit_cents"]
    query = (Path(__file__).parents[1] / "sql" / "analytics-report.sql").read_text(encoding="utf-8")
    db = sqlite3.connect(db_path)
    try:
        rows = db.execute(query, dates).fetchall()
    finally:
        db.close()
    assert expected == 96_000
    assert sum(row[9] for row in rows) == expected


def test_page_allows_only_its_own_scripts(client: TestClient):
    assert "default-src 'self'" in client.get("/").headers["Content-Security-Policy"]
    assert "Content-Security-Policy" not in client.get("/docs").headers
    assert client.post("/api/sales", json=sale(), headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403


def test_foreign_host_is_rejected_for_reads_and_writes(tmp_path: Path):
    """DNS rebinding: чужой домен указывает на 127.0.0.1, Origin совпадает с Host."""
    with TestClient(create_app(tmp_path / "test.db"), base_url="http://evil.example:8002") as client:
        same_origin = {"Origin": "http://evil.example:8002"}
        assert client.get("/api/dashboard").status_code == 400
        assert client.post("/api/purchases", json=purchase(), headers=same_origin).status_code == 400
        assert client.post("/api/reset", json={"confirm": True}, headers=same_origin).status_code == 400
    with local_client(tmp_path / "test.db") as client:
        assert dashboard(client)["totals"]["sales_count"] == 3
    with TestClient(create_app(tmp_path / "test.db"), base_url="http://localhost:8002") as client:
        assert client.get("/api/dashboard").status_code == 200


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/purchases", purchase(qty=100_000, unit_cost="1000001")),
        ("/api/sales", sale(qty=2000, unit_price="60000000")),
    ],
)
def test_operation_total_is_limited(client: TestClient, path: str, body: dict):
    response = client.post(path, json=body)
    assert response.status_code == 422
    assert response.json()["detail"] == "Сумма одной операции не может быть больше 100 млрд ₽"


def test_too_large_price_is_explained(client: TestClient):
    response = client.post("/api/purchases", json=purchase(unit_cost="100000000"))
    assert response.json()["detail"] == "Цена закупки: не больше 99 999 999,99"


def test_largest_allowed_operations_keep_the_report_working(client: TestClient):
    for _ in range(100):
        assert client.post("/api/purchases", json=purchase(product_name="Крупный", qty=1000, unit_cost="99999999.99")).status_code == 201
        assert client.post("/api/sales", json=sale(product_name="Крупный", qty=1000, unit_price="99999999.99")).status_code == 201
    data = dashboard(client)
    assert data["totals"]["revenue_cents"] == 690_000 + 100 * 1000 * 9_999_999_999
    assert data["totals"]["revenue_cents"] < 2**53


def test_database_error_gets_a_readable_answer(client: TestClient, monkeypatch):
    import sqlite3 as db_module
    import app.main as main

    def locked(*_):
        raise db_module.OperationalError("database is locked")

    monkeypatch.setattr(main, "build_dashboard", locked)
    response = client.get("/api/dashboard")
    assert response.status_code == 503
    assert "Повторите" in response.json()["detail"]


def test_purchase_edit_recalculates_past_sales(client: TestClient):
    first = next(item for item in client.get("/api/purchases").json() if item["date"] == "2026-12-01")
    edited = purchase(purchase_date="2026-12-01", product_name="Товар А", qty=1, unit_cost=500)
    assert client.put(f"/api/purchases/{first['id']}", json=edited).status_code == 200
    data = dashboard(client)
    sale_of_two = next(item for item in data["sales"] if item["date"] == "2026-12-05")
    assert sale_of_two["cogs_cents"] == 50_000 + 100_000
    assert data["totals"]["profit_cents"] == 161_000 + 30_000


def test_purchase_can_be_moved_to_a_later_date(client: TestClient):
    first = next(item for item in client.get("/api/purchases").json() if item["date"] == "2026-12-01")
    moved = purchase(purchase_date="2026-12-06", product_name="Товар А", qty=1, unit_cost=800)
    # После переноса продаже от 05.12 хватает только партии от 03.12, а продаже от 06.12 достаётся перенесённая
    assert client.put(f"/api/purchases/{first['id']}", json=moved).status_code == 200
    sales = {item["date"]: item for item in dashboard(client)["sales"]}
    assert [(lot["qty"], lot["unit_cost_cents"]) for lot in sales["2026-12-05"]["allocations"]] == [(2, 100_000)]
    assert [(lot["qty"], lot["unit_cost_cents"]) for lot in sales["2026-12-06"]["allocations"]] == [(1, 100_000)]


def test_free_purchase_can_be_deleted(client: TestClient):
    assert client.post("/api/purchases", json=purchase(purchase_date="2026-12-08", product_name="Плед", qty=2)).status_code == 201
    plaid = next(item for item in client.get("/api/purchases").json() if item["product_name"] == "Плед")
    assert client.delete(f"/api/purchases/{plaid['id']}").status_code == 200
    assert "Плед" not in {item["product_name"] for item in dashboard(client)["stock"]}
    assert client.delete(f"/api/purchases/{plaid['id']}").status_code == 404


def test_purchases_come_in_pages(tmp_path: Path):
    db_path = tmp_path / "big.db"
    with local_client(db_path):
        pass
    with sqlite3.connect(db_path) as db:
        db.executemany(
            "INSERT INTO purchases (purchase_date, product_id, qty, unit_cost_cents) VALUES ('2026-01-01', 1, 1, 100)",
            [()] * 250,
        )
    with local_client(db_path) as client:
        first = dashboard(client)["purchases"]
        rest = client.get("/api/purchases?offset=200").json()
    assert (len(first), len(rest)) == (200, 53)
    assert len({item["id"] for item in first + rest}) == 253
