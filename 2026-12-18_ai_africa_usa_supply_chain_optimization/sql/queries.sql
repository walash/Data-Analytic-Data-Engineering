-- ===========================================================================
-- AI-Powered Supply Chain Optimization: Africa-USA Trade Analytics
-- Analytical queries against data/supply_chain.db (built by src/loading/load.py)
--
-- Run with:  sqlite3 data/supply_chain.db < sql/queries.sql
-- Requires SQLite >= 3.25 for window functions.
-- ===========================================================================

.headers on
.mode column

-- ---------------------------------------------------------------------------
-- Q1. Top countries by trade openness per year
-- Trade openness = exports + imports (% of GDP). Ranks every country inside
-- each year and keeps the top 3. Nigeria is excluded automatically because the
-- World Bank does not publish its trade shares for 2015-2023 (NULL values).
-- ---------------------------------------------------------------------------
SELECT year, rank_in_year, country_name, ROUND(trade_openness, 2) AS trade_openness
FROM (
    SELECT t.year,
           c.country_name,
           t.trade_openness,
           RANK() OVER (PARTITION BY t.year ORDER BY t.trade_openness DESC) AS rank_in_year
    FROM trade_metrics t
    JOIN countries c USING (country_code)
    WHERE t.trade_openness IS NOT NULL
)
WHERE rank_in_year <= 3
ORDER BY year, rank_in_year;

-- ---------------------------------------------------------------------------
-- Q2. LPI score trends over time
-- One row per country with its score in each LPI survey edition and the net
-- change between the first (2010) and latest available survey.
-- ---------------------------------------------------------------------------
SELECT c.country_name,
       ROUND(MAX(CASE WHEN l.year = 2010 THEN l.lpi_score END), 2) AS lpi_2010,
       ROUND(MAX(CASE WHEN l.year = 2012 THEN l.lpi_score END), 2) AS lpi_2012,
       ROUND(MAX(CASE WHEN l.year = 2014 THEN l.lpi_score END), 2) AS lpi_2014,
       ROUND(MAX(CASE WHEN l.year = 2016 THEN l.lpi_score END), 2) AS lpi_2016,
       ROUND(MAX(CASE WHEN l.year = 2018 THEN l.lpi_score END), 2) AS lpi_2018,
       ROUND(MAX(CASE WHEN l.year = 2022 THEN l.lpi_score END), 2) AS lpi_2022,
       ROUND(
           (SELECT l2.lpi_score FROM lpi_scores l2
             WHERE l2.country_code = l.country_code ORDER BY l2.year DESC LIMIT 1)
         - (SELECT l3.lpi_score FROM lpi_scores l3
             WHERE l3.country_code = l.country_code ORDER BY l3.year ASC LIMIT 1), 2
       ) AS change_first_to_latest
FROM lpi_scores l
JOIN countries c USING (country_code)
GROUP BY l.country_code, c.country_name
ORDER BY lpi_2022 DESC;

-- ---------------------------------------------------------------------------
-- Q3. Correlation between LPI and trade openness
-- Pearson correlation computed with aggregate arithmetic (SQLite has no
-- CORR()). Uses the as-of matched LPI score in the enriched panel, overall
-- and for the African subset only.
-- ---------------------------------------------------------------------------
WITH pairs AS (
    SELECT 'All countries' AS scope, lpi_score AS x, trade_openness AS y
    FROM supply_chain_enriched
    WHERE lpi_score IS NOT NULL AND trade_openness IS NOT NULL
    UNION ALL
    SELECT 'Africa only', lpi_score, trade_openness
    FROM supply_chain_enriched
    WHERE region = 'Africa' AND lpi_score IS NOT NULL AND trade_openness IS NOT NULL
)
SELECT scope,
       COUNT(*) AS n_obs,
       ROUND(
           (COUNT(*) * SUM(x * y) - SUM(x) * SUM(y)) /
           (SQRT(COUNT(*) * SUM(x * x) - SUM(x) * SUM(x)) *
            SQRT(COUNT(*) * SUM(y * y) - SUM(y) * SUM(y))), 3
       ) AS pearson_r_lpi_vs_openness
FROM pairs
GROUP BY scope;

-- ---------------------------------------------------------------------------
-- Q4. USA vs Africa average trade metrics comparison
-- Averages each metric over 2015-2023 for the USA and for the six African
-- economies combined.
-- ---------------------------------------------------------------------------
SELECT CASE WHEN country_code = 'USA' THEN 'United States' ELSE 'Africa (6-country avg)' END
           AS group_name,
       ROUND(AVG(exports_pct_gdp), 2)               AS avg_exports_pct_gdp,
       ROUND(AVG(imports_pct_gdp), 2)               AS avg_imports_pct_gdp,
       ROUND(AVG(trade_openness), 2)                AS avg_trade_openness,
       ROUND(AVG(trade_balance), 2)                 AS avg_trade_balance_pct_gdp,
       ROUND(AVG(lpi_score), 2)                     AS avg_lpi_score,
       ROUND(AVG(supply_chain_efficiency_score), 2) AS avg_efficiency_score,
       ROUND(AVG(gdp_usd) / 1e9, 1)                 AS avg_gdp_usd_billions
FROM supply_chain_enriched
GROUP BY group_name
ORDER BY group_name DESC;

-- ---------------------------------------------------------------------------
-- Q5. Countries with improving vs declining trade balance
-- Compares the trade balance (% of GDP) in the first and last year with data
-- (trade_balance = exports_pct_gdp - imports_pct_gdp).
-- ---------------------------------------------------------------------------
WITH bounds AS (
    SELECT country_code,
           MIN(year) AS first_year,
           MAX(year) AS last_year
    FROM supply_chain_enriched
    WHERE trade_balance IS NOT NULL
    GROUP BY country_code
)
SELECT c.country_name,
       b.first_year,
       ROUND(f.trade_balance, 2) AS first_balance,
       b.last_year,
       ROUND(l.trade_balance, 2) AS last_balance,
       ROUND(l.trade_balance - f.trade_balance, 2) AS change_pp,
       -- Changes within +/-0.5 percentage points are treated as flat.
       CASE WHEN l.trade_balance - f.trade_balance > 0.5 THEN 'Improving'
            WHEN l.trade_balance - f.trade_balance < -0.5 THEN 'Declining'
            ELSE 'Flat' END AS trend
FROM bounds b
JOIN supply_chain_enriched f ON f.country_code = b.country_code AND f.year = b.first_year
JOIN supply_chain_enriched l ON l.country_code = b.country_code AND l.year = b.last_year
JOIN countries c ON c.country_code = b.country_code
ORDER BY change_pp DESC;

-- ---------------------------------------------------------------------------
-- Q6. Window function: rank countries by LPI within each survey year
-- DENSE_RANK per survey edition plus the gap to that year's leader.
-- ---------------------------------------------------------------------------
SELECT l.year,
       DENSE_RANK() OVER (PARTITION BY l.year ORDER BY l.lpi_score DESC) AS lpi_rank,
       c.country_name,
       ROUND(l.lpi_score, 2) AS lpi_score,
       ROUND(MAX(l.lpi_score) OVER (PARTITION BY l.year) - l.lpi_score, 2) AS gap_to_leader
FROM lpi_scores l
JOIN countries c USING (country_code)
ORDER BY l.year, lpi_rank;

-- ---------------------------------------------------------------------------
-- Q7. Year-over-year growth in exports
-- LAG() gives the prior year's export share; growth is reported both in
-- percentage points and as a relative percentage change.
-- ---------------------------------------------------------------------------
SELECT c.country_name,
       t.year,
       ROUND(t.exports_pct_gdp, 2) AS exports_pct_gdp,
       ROUND(t.exports_pct_gdp
             - LAG(t.exports_pct_gdp) OVER (PARTITION BY t.country_code ORDER BY t.year), 2)
           AS yoy_change_pp,
       ROUND(100.0 * (t.exports_pct_gdp
             - LAG(t.exports_pct_gdp) OVER (PARTITION BY t.country_code ORDER BY t.year))
             / LAG(t.exports_pct_gdp) OVER (PARTITION BY t.country_code ORDER BY t.year), 1)
           AS yoy_growth_pct
FROM trade_metrics t
JOIN countries c USING (country_code)
WHERE t.exports_pct_gdp IS NOT NULL
ORDER BY c.country_name, t.year;

-- ---------------------------------------------------------------------------
-- Q8. Supply chain efficiency leaders
-- Latest-year composite efficiency score (60% LPI, 40% trade openness),
-- 2015-2023 average, and the model's next-year export forecast.
-- ---------------------------------------------------------------------------
SELECT c.country_name,
       c.region,
       e.year AS latest_year,
       ROUND(e.supply_chain_efficiency_score, 2) AS efficiency_score_latest,
       ROUND(avg_e.avg_score, 2)                 AS efficiency_score_avg_2015_2023,
       e.efficiency_score_components,
       ROUND(p.predicted_exports_pct_gdp_next_year, 2) AS forecast_exports_pct_gdp,
       p.prediction_year
FROM supply_chain_enriched e
JOIN countries c USING (country_code)
JOIN (SELECT country_code, AVG(supply_chain_efficiency_score) AS avg_score
        FROM supply_chain_enriched GROUP BY country_code) avg_e USING (country_code)
LEFT JOIN ml_predictions p ON p.country_code = e.country_code AND p.year = e.year
WHERE e.year = (SELECT MAX(year) FROM supply_chain_enriched)
ORDER BY efficiency_score_latest DESC;
