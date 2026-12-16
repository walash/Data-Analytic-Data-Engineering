-- =====================================================================
-- Africa-USA Diaspora Remittances - Analytical Queries
-- Database : data/remittances.db (SQLite, built by src/loading/load.py)
-- Tables   : remittances_fact, country_dim, yearly_summary
-- Source   : World Bank WDI, BX.TRF.PWKR.CD.DT
--            (Personal remittances, received, current US$)
-- Run with : sqlite3 data/remittances.db < sql/queries.sql
-- =====================================================================


-- ---------------------------------------------------------------------
-- 1. Top 10 African remittance recipients in 2023
--    Excludes the USA reference row and shows share of the 2023 African total.
-- ---------------------------------------------------------------------
SELECT
    f.country_name,
    f.region,
    ROUND(f.remittances_billion_usd, 2) AS remittances_billion_usd,
    ROUND(100.0 * f.remittances_usd /
          SUM(f.remittances_usd) OVER (), 2) AS share_of_africa_pct
FROM remittances_fact f
WHERE f.year = 2023
  AND f.region <> 'USA'
ORDER BY f.remittances_usd DESC
LIMIT 10;


-- ---------------------------------------------------------------------
-- 2. Year-over-year growth trend for Nigeria
--    Nigeria is the largest African recipient in most years of the series.
-- ---------------------------------------------------------------------
SELECT
    year,
    ROUND(remittances_billion_usd, 2) AS remittances_billion_usd,
    yoy_growth_pct,
    CASE
        WHEN yoy_growth_pct IS NULL THEN 'baseline'
        WHEN yoy_growth_pct >= 0    THEN 'growth'
        ELSE 'decline'
    END AS trend
FROM remittances_fact
WHERE country_code = 'NGA'
ORDER BY year;


-- ---------------------------------------------------------------------
-- 3. Regional aggregation: total remittances by African region per year
-- ---------------------------------------------------------------------
SELECT
    region,
    year,
    COUNT(DISTINCT country_code)            AS countries_reporting,
    ROUND(SUM(remittances_usd) / 1e9, 2)    AS total_billion_usd
FROM remittances_fact
WHERE region <> 'USA'
GROUP BY region, year
ORDER BY region, year;


-- ---------------------------------------------------------------------
-- 4. Fastest-growing recipients: compound annual growth rate (CAGR)
--    CAGR = (last / first) ^ (1 / years) - 1, using each country's first
--    and last reported year in 2010-2023. SQLite builds without math functions
--    (SQLITE_ENABLE_MATH_FUNCTIONS) cannot run EXP/LN, so the plain ratio
--    growth_multiple is also returned and used for ordering.
--    Countries with fewer than 5 years of history are excluded.
-- ---------------------------------------------------------------------
WITH bounds AS (
    SELECT country_code,
           MIN(year) AS first_year,
           MAX(year) AS last_year
    FROM remittances_fact
    WHERE region <> 'USA'
    GROUP BY country_code
    HAVING MAX(year) - MIN(year) >= 5
),
endpoints AS (
    SELECT b.country_code,
           b.first_year,
           b.last_year,
           s.remittances_usd AS first_value,
           e.remittances_usd AS last_value
    FROM bounds b
    JOIN remittances_fact s
      ON s.country_code = b.country_code AND s.year = b.first_year
    JOIN remittances_fact e
      ON e.country_code = b.country_code AND e.year = b.last_year
    WHERE s.remittances_usd > 0
)
SELECT
    d.country_name,
    e.first_year,
    e.last_year,
    ROUND(e.first_value / 1e9, 3) AS first_billion_usd,
    ROUND(e.last_value / 1e9, 3)  AS last_billion_usd,
    ROUND(e.last_value / e.first_value, 2) AS growth_multiple,
    ROUND(100.0 * (EXP(LN(e.last_value / e.first_value)
                       / (e.last_year - e.first_year)) - 1), 2) AS cagr_pct
FROM endpoints e
JOIN country_dim d ON d.country_code = e.country_code
ORDER BY growth_multiple DESC
LIMIT 10;


-- ---------------------------------------------------------------------
-- 5. Window function: rank African countries by remittances within each year
--    Shows the top 5 per year plus the gap to the #1 recipient.
-- ---------------------------------------------------------------------
WITH ranked AS (
    SELECT
        year,
        country_name,
        remittances_billion_usd,
        RANK() OVER (PARTITION BY year
                     ORDER BY remittances_usd DESC) AS rank_in_year,
        MAX(remittances_billion_usd) OVER (PARTITION BY year) AS leader_bn
    FROM remittances_fact
    WHERE region <> 'USA'
)
SELECT
    year,
    rank_in_year,
    country_name,
    ROUND(remittances_billion_usd, 2)             AS remittances_billion_usd,
    ROUND(leader_bn - remittances_billion_usd, 2) AS gap_to_leader_bn
FROM ranked
WHERE rank_in_year <= 5
ORDER BY year, rank_in_year;


-- ---------------------------------------------------------------------
-- 6. Consistent growers: positive YoY growth in 8+ of the last 10 years
--    (2014-2023 growth observations).
-- ---------------------------------------------------------------------
SELECT
    country_name,
    region,
    SUM(CASE WHEN yoy_growth_pct > 0 THEN 1 ELSE 0 END) AS positive_years,
    COUNT(yoy_growth_pct)                               AS years_observed,
    ROUND(AVG(yoy_growth_pct), 2)                       AS avg_yoy_growth_pct
FROM remittances_fact
WHERE year BETWEEN 2014 AND 2023
  AND region <> 'USA'
GROUP BY country_code, country_name, region
HAVING SUM(CASE WHEN yoy_growth_pct > 0 THEN 1 ELSE 0 END) >= 8
ORDER BY positive_years DESC, avg_yoy_growth_pct DESC;


-- ---------------------------------------------------------------------
-- 7. USA benchmark vs top African recipients
--    The dataset holds remittances RECEIVED (BX.TRF.PWKR.CD.DT). The USA
--    row is therefore remittances received by the USA, used here as a
--    benchmark against the five largest African recipients each year.
--    (Remittances SENT/paid by the USA are World Bank indicator
--    BM.TRF.PWKR.CD.DT and are not loaded in this pipeline.)
-- ---------------------------------------------------------------------
WITH usa AS (
    SELECT year, remittances_usd AS usa_usd
    FROM remittances_fact
    WHERE country_code = 'USA'
),
top_africa AS (
    SELECT year, country_name, remittances_usd
    FROM (
        SELECT year, country_name, remittances_usd,
               ROW_NUMBER() OVER (PARTITION BY year
                                  ORDER BY remittances_usd DESC) AS rn
        FROM remittances_fact
        WHERE region <> 'USA'
    )
    WHERE rn <= 5
)
SELECT
    t.year,
    t.country_name,
    ROUND(t.remittances_usd / 1e9, 2)    AS africa_country_bn,
    ROUND(u.usa_usd / 1e9, 2)            AS usa_received_bn,
    ROUND(t.remittances_usd / u.usa_usd, 2) AS ratio_to_usa
FROM top_africa t
JOIN usa u ON u.year = t.year
WHERE t.year IN (2010, 2015, 2020, 2023)
ORDER BY t.year, t.remittances_usd DESC;


-- ---------------------------------------------------------------------
-- 8. Period comparison: 2010-2015 average vs 2018-2023 average
--    Percentage change between the two six-year windows per country.
-- ---------------------------------------------------------------------
WITH periods AS (
    SELECT
        country_code,
        country_name,
        region,
        AVG(CASE WHEN year BETWEEN 2010 AND 2015
                 THEN remittances_usd END) AS avg_2010_2015,
        AVG(CASE WHEN year BETWEEN 2018 AND 2023
                 THEN remittances_usd END) AS avg_2018_2023
    FROM remittances_fact
    GROUP BY country_code, country_name, region
)
SELECT
    country_name,
    region,
    ROUND(avg_2010_2015 / 1e9, 3) AS avg_2010_2015_bn,
    ROUND(avg_2018_2023 / 1e9, 3) AS avg_2018_2023_bn,
    ROUND(100.0 * (avg_2018_2023 - avg_2010_2015) / avg_2010_2015, 1)
        AS pct_change
FROM periods
WHERE avg_2010_2015 IS NOT NULL
  AND avg_2018_2023 IS NOT NULL
  AND avg_2010_2015 > 0
ORDER BY pct_change DESC;
