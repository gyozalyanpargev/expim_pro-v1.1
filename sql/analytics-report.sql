-- SQL-отчёт по товарам и маркетплейсам.
-- FIFO и расходы предварительно агрегируются на уровне продажи, чтобы JOIN не задваивал суммы.
WITH fifo_cogs AS (
    SELECT
        sale_id,
        SUM(qty * unit_cost_cents) AS cogs_cents
    FROM sale_fifo_allocations
    GROUP BY sale_id
),
sale_financials AS (
    SELECT
        s.id AS sale_id,
        p.name AS product_name,
        s.marketplace,
        s.qty,
        s.qty * s.unit_price_cents AS revenue_cents,
        COALESCE(fc.cogs_cents, 0) AS cogs_cents,
        s.commission_cents,
        s.logistics_cents,
        s.ads_cents
    FROM sales s
    JOIN products p ON p.id = s.product_id
    LEFT JOIN fifo_cogs fc ON fc.sale_id = s.id
    WHERE (:date_from IS NULL OR s.sale_date >= :date_from)
      AND (:date_to IS NULL OR s.sale_date <= :date_to)
)
SELECT
    product_name,
    marketplace,
    COUNT(*) AS sales_count,
    SUM(qty) AS sold_qty,
    SUM(revenue_cents) AS revenue_cents,
    SUM(cogs_cents) AS fifo_cogs_cents,
    SUM(commission_cents) AS commission_cents,
    SUM(logistics_cents) AS logistics_cents,
    SUM(ads_cents) AS ads_cents,
    SUM(revenue_cents - cogs_cents - commission_cents - logistics_cents - ads_cents) AS profit_cents,
    ROUND(
        100.0 * SUM(revenue_cents - cogs_cents - commission_cents - logistics_cents - ads_cents)
        / NULLIF(SUM(revenue_cents), 0),
        2
    ) AS margin_percent
FROM sale_financials
GROUP BY product_name, marketplace
ORDER BY profit_cents DESC, product_name, marketplace;
