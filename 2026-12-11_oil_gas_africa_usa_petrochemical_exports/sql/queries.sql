-- =============================================================================
-- Africa & USA Petrochemical Exports - Analytical Queries (SQLite)
-- Database : data/petrochemical_exports.db  (built by src/loading/load.py)
-- Run      : sqlite3 -header -column data/petrochemical_exports.db < sql/queries.sql
-- =============================================================================


-- -----------------------------------------------------------------------------
-- Q1. Latest-year petrochemical export leaderboard
-- Ranks every country by export value in the most recent year and shows its
-- share of the combined Africa + USA total.
-- -----------------------------------------------------------------------------
SELECT
    f.country,
    f.region_group,
    f.year,
    f.petrochemical_export_value_musd                      AS export_value_musd,
    ROUND(f.share_of_year_exports_pct, 2)                  AS share_pct,
    RANK() OVER (ORDER BY f.petrochemical_export_value_musd DESC) AS export_rank
FROM fact_petrochemical f
WHERE f.year = (SELECT MAX(year) FROM fact_petrochemical)
ORDER BY export_rank;


-- -----------------------------------------------------------------------------
-- Q2. Africa vs USA: annual export value, crude output and the USA/Africa gap
-- Shows how many times larger US petrochemical exports are than the five
-- African producers combined, year by year.
-- -----------------------------------------------------------------------------
SELECT
    a.year,
    a.petrochemical_export_value_musd                       AS africa_exports_musd,
    u.petrochemical_export_value_musd                       AS usa_exports_musd,
    ROUND(u.petrochemical_export_value_musd * 1.0
          / a.petrochemical_export_value_musd, 1)           AS usa_to_africa_ratio,
    a.crude_oil_production_kbd                              AS africa_crude_kbd,
    u.crude_oil_production_kbd                              AS usa_crude_kbd
FROM regional_summary a
JOIN regional_summary u
  ON u.year = a.year AND u.region_group = 'USA'
WHERE a.region_group = 'Africa'
ORDER BY a.year;


-- -----------------------------------------------------------------------------
-- Q3. Compound annual growth rate (CAGR) of exports, first to last year
-- Identifies which producers expanded petrochemical exports fastest.
-- -----------------------------------------------------------------------------
WITH bounds AS (
    SELECT country,
           MIN(year) AS first_year,
           MAX(year) AS last_year
    FROM fact_petrochemical
    GROUP BY country
)
SELECT
    b.country,
    b.first_year,
    b.last_year,
    f0.petrochemical_export_value_musd AS first_value_musd,
    f1.petrochemical_export_value_musd AS last_value_musd,
    ROUND((POWER(f1.petrochemical_export_value_musd * 1.0 / f0.petrochemical_export_value_musd,
                 1.0 / (b.last_year - b.first_year)) - 1) * 100, 2) AS export_cagr_pct
FROM bounds b
JOIN fact_petrochemical f0 ON f0.country = b.country AND f0.year = b.first_year
JOIN fact_petrochemical f1 ON f1.country = b.country AND f1.year = b.last_year
ORDER BY export_cagr_pct DESC;


-- -----------------------------------------------------------------------------
-- Q4. Value-add intensity: export value generated per kb/d of crude produced
-- Higher values indicate more downstream processing (refining/petrochemicals)
-- relative to raw crude output. Averaged over the full period.
-- -----------------------------------------------------------------------------
SELECT
    country,
    region_group,
    ROUND(AVG(export_value_per_kbd_musd), 3)  AS avg_export_musd_per_kbd,
    ROUND(AVG(refining_coverage_ratio), 3)    AS avg_refining_coverage_ratio,
    ROUND(AVG(refinery_capacity_kbd), 0)      AS avg_refinery_capacity_kbd
FROM fact_petrochemical
GROUP BY country, region_group
ORDER BY avg_export_musd_per_kbd DESC;


-- -----------------------------------------------------------------------------
-- Q5. COVID-19 shock and recovery: 2019 vs 2020 vs 2022 exports by country
-- Measures the 2020 contraction and the 2022 commodity-price rebound.
-- -----------------------------------------------------------------------------
SELECT
    country,
    MAX(CASE WHEN year = 2019 THEN petrochemical_export_value_musd END) AS exports_2019,
    MAX(CASE WHEN year = 2020 THEN petrochemical_export_value_musd END) AS exports_2020,
    MAX(CASE WHEN year = 2022 THEN petrochemical_export_value_musd END) AS exports_2022,
    ROUND(100.0 * (MAX(CASE WHEN year = 2020 THEN petrochemical_export_value_musd END)
                 - MAX(CASE WHEN year = 2019 THEN petrochemical_export_value_musd END))
                 / MAX(CASE WHEN year = 2019 THEN petrochemical_export_value_musd END), 1) AS covid_change_pct,
    ROUND(100.0 * (MAX(CASE WHEN year = 2022 THEN petrochemical_export_value_musd END)
                 - MAX(CASE WHEN year = 2019 THEN petrochemical_export_value_musd END))
                 / MAX(CASE WHEN year = 2019 THEN petrochemical_export_value_musd END), 1) AS vs_2019_in_2022_pct
FROM fact_petrochemical
GROUP BY country
ORDER BY covid_change_pct;


-- -----------------------------------------------------------------------------
-- Q6. Oil dependency: average oil rents (% GDP) and fuel export concentration
-- From World Bank indicators, including South Africa as a non-producer benchmark.
-- -----------------------------------------------------------------------------
SELECT
    w.country_name,
    w.region,
    ROUND(AVG(CASE WHEN w.indicator_name = 'oil_rents_pct_gdp' THEN w.value END), 2)            AS avg_oil_rents_pct_gdp,
    ROUND(AVG(CASE WHEN w.indicator_name = 'fuel_exports_pct_merchandise' THEN w.value END), 2) AS avg_fuel_exports_pct,
    ROUND(AVG(CASE WHEN w.indicator_name = 'electricity_from_oil_pct' THEN w.value END), 2)     AS avg_power_from_oil_pct,
    ROUND(MAX(CASE WHEN w.indicator_name = 'gdp_current_usd' THEN w.value END) / 1e9, 1)        AS peak_gdp_busd
FROM worldbank_indicators w
GROUP BY w.country_name, w.region
ORDER BY avg_oil_rents_pct_gdp DESC;


-- -----------------------------------------------------------------------------
-- Q7. Year-over-year export volatility per country
-- Standard deviation of YoY growth (computed via variance identity) flags the
-- most unstable export earners - e.g. Libya amid political disruption.
-- -----------------------------------------------------------------------------
SELECT
    country,
    COUNT(export_value_yoy_pct)                                   AS yoy_obs,
    ROUND(AVG(export_value_yoy_pct), 2)                           AS mean_yoy_pct,
    ROUND(SQRT(AVG(export_value_yoy_pct * export_value_yoy_pct)
               - AVG(export_value_yoy_pct) * AVG(export_value_yoy_pct)), 2) AS stddev_yoy_pct,
    ROUND(MIN(export_value_yoy_pct), 2)                           AS worst_yoy_pct,
    ROUND(MAX(export_value_yoy_pct), 2)                           AS best_yoy_pct
FROM fact_petrochemical
WHERE export_value_yoy_pct IS NOT NULL
GROUP BY country
ORDER BY stddev_yoy_pct DESC;


-- -----------------------------------------------------------------------------
-- Q8. Natural gas leverage: gas output vs petrochemical exports with 3-year
-- moving average of exports (window function). Gas is the main feedstock for
-- ethylene/ammonia/methanol, so the two series should move together.
-- -----------------------------------------------------------------------------
SELECT
    country,
    year,
    natural_gas_production_bcm,
    petrochemical_export_value_musd,
    ROUND(AVG(petrochemical_export_value_musd) OVER (
            PARTITION BY country ORDER BY year
            ROWS BETWEEN 2 PRECEDING AND CURRENT ROW), 1)  AS exports_3yr_moving_avg,
    ROUND(petrochemical_export_value_musd / natural_gas_production_bcm, 2) AS export_musd_per_bcm_gas
FROM fact_petrochemical
WHERE natural_gas_production_bcm > 0
ORDER BY country, year;
