-- ===========================================================================
-- Mental Health in Africa & USA - analytical queries
-- Target: SQLite database data/mental_health.db (built by src/loading/load.py)
-- Run:    sqlite3 -header -column data/mental_health.db < sql/queries.sql
-- ===========================================================================


-- ---------------------------------------------------------------------------
-- Q1. Psychiatrist workforce: Africa vs USA
-- Latest psychiatrists per 100k for every reporting country, with the gap
-- versus the USA expressed as a multiple. Highlights the scale of the
-- specialist workforce shortage across the continent.
-- ---------------------------------------------------------------------------
WITH latest AS (
    SELECT f.country_code, f.value, f.year,
           ROW_NUMBER() OVER (PARTITION BY f.country_code ORDER BY f.year DESC) AS rn
    FROM fact_mh_indicator f
    WHERE f.indicator_code = 'MH_6'
),
usa AS (
    SELECT value AS usa_value FROM latest WHERE country_code = 'USA' AND rn = 1
)
SELECT c.country_name,
       c.sub_region,
       l.year,
       ROUND(l.value, 3)                                       AS psychiatrists_per_100k,
       ROUND(u.usa_value / NULLIF(l.value, 0), 1)              AS usa_multiple
FROM latest l
JOIN dim_country c ON c.country_code = l.country_code
CROSS JOIN usa u
WHERE l.rn = 1
ORDER BY l.value DESC;


-- ---------------------------------------------------------------------------
-- Q2. Regional summary of mental-health system capacity
-- Average, minimum and maximum of each capacity indicator by sub-region,
-- using the latest observation per country. Aggregation + GROUP BY.
-- ---------------------------------------------------------------------------
WITH latest AS (
    SELECT f.*,
           ROW_NUMBER() OVER (PARTITION BY f.country_code, f.indicator_code
                              ORDER BY f.year DESC) AS rn
    FROM fact_mh_indicator f
    WHERE f.indicator_code IN ('MH_6', 'MH_10', 'MH_16')
)
SELECT c.sub_region,
       i.indicator_name,
       COUNT(*)                 AS countries_reporting,
       ROUND(AVG(l.value), 3)   AS avg_value,
       ROUND(MIN(l.value), 3)   AS min_value,
       ROUND(MAX(l.value), 3)   AS max_value
FROM latest l
JOIN dim_country   c ON c.country_code   = l.country_code
JOIN dim_indicator i ON i.indicator_code = l.indicator_code
WHERE l.rn = 1
GROUP BY c.sub_region, i.indicator_name
ORDER BY i.indicator_name, avg_value DESC;


-- ---------------------------------------------------------------------------
-- Q3. Suicide-rate ranking (latest year, SDG 3.4.2 crude rate)
-- RANK() places every country and a whole-table window AVG() shows how far
-- each country sits from the average across African countries.
-- ---------------------------------------------------------------------------
WITH latest_year AS (
    SELECT MAX(year) AS yr FROM fact_mh_indicator WHERE indicator_code = 'SDGSUICIDE'
),
rates AS (
    SELECT f.country_code, f.value, f.low, f.high
    FROM fact_mh_indicator f, latest_year y
    WHERE f.indicator_code = 'SDGSUICIDE' AND f.year = y.yr
)
SELECT RANK() OVER (ORDER BY r.value DESC)                             AS suicide_rank,
       c.country_name,
       c.region,
       r.value                                                        AS crude_suicide_rate,
       r.low || ' - ' || r.high                                        AS uncertainty_interval,
       ROUND(r.value - AVG(CASE WHEN c.region = 'Africa' THEN r.value END) OVER (), 2)
                                                                       AS diff_vs_africa_avg
FROM rates r
JOIN dim_country c ON c.country_code = r.country_code
ORDER BY suicide_rank;


-- ---------------------------------------------------------------------------
-- Q4. Change in crude suicide rate between 2022 and 2023
-- Self-join on the fact table to compare consecutive years per country.
-- ---------------------------------------------------------------------------
SELECT c.country_name,
       prev.value                              AS rate_2022,
       curr.value                              AS rate_2023,
       ROUND(curr.value - prev.value, 2)       AS abs_change,
       ROUND(100.0 * (curr.value - prev.value) / NULLIF(prev.value, 0), 1) AS pct_change
FROM fact_mh_indicator curr
JOIN fact_mh_indicator prev
  ON prev.country_code   = curr.country_code
 AND prev.indicator_code = curr.indicator_code
 AND prev.year           = curr.year - 1
JOIN dim_country c ON c.country_code = curr.country_code
WHERE curr.indicator_code = 'SDGSUICIDE'
  AND curr.year = 2023
ORDER BY abs_change DESC, c.country_name;


-- ---------------------------------------------------------------------------
-- Q5. Government health spending trend (2014 -> latest)
-- FIRST_VALUE / LAST_VALUE window functions give the start and end of each
-- country's series, and countries are ranked by total change in percentage points.
-- ---------------------------------------------------------------------------
WITH series AS (
    SELECT e.country_code,
           e.year,
           FIRST_VALUE(e.value) OVER w AS first_value,
           LAST_VALUE(e.value)  OVER w AS last_value,
           FIRST_VALUE(e.year)  OVER w AS first_year,
           LAST_VALUE(e.year)   OVER w AS last_year
    FROM fact_health_expenditure e
    WINDOW w AS (PARTITION BY e.country_code ORDER BY e.year
                 ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING)
)
SELECT DISTINCT c.country_name,
       c.region,
       s.first_year,
       ROUND(s.first_value, 2)                  AS pct_gdp_start,
       s.last_year,
       ROUND(s.last_value, 2)                   AS pct_gdp_end,
       ROUND(s.last_value - s.first_value, 2)   AS change_pp
FROM series s
JOIN dim_country c ON c.country_code = s.country_code
ORDER BY change_pp DESC;


-- ---------------------------------------------------------------------------
-- Q6. Spending vs psychiatrist density
-- Joins the WHO workforce fact to the World Bank spending fact for the same
-- year (2016, the WHO Mental Health Atlas reference year, or 2015/2017 when
-- that is the country's reporting year) and buckets countries by spend.
-- ---------------------------------------------------------------------------
SELECT c.country_name,
       f.year,
       ROUND(f.value, 3)  AS psychiatrists_per_100k,
       ROUND(e.value, 2)  AS govt_health_exp_pct_gdp,
       CASE
           WHEN e.value < 1 THEN 'Low (<1% GDP)'
           WHEN e.value < 3 THEN 'Medium (1-3% GDP)'
           ELSE 'High (>=3% GDP)'
       END                AS spend_band
FROM fact_mh_indicator f
JOIN fact_health_expenditure e
  ON e.country_code = f.country_code
 AND e.year         = f.year
JOIN dim_country c ON c.country_code = f.country_code
WHERE f.indicator_code = 'MH_6'
ORDER BY e.value DESC;


-- ---------------------------------------------------------------------------
-- Q7. Long-run age-standardized suicide trend with moving average
-- 3-year moving average and year-over-year change using AVG() OVER and LAG().
-- ---------------------------------------------------------------------------
SELECT c.country_name,
       f.year,
       f.value                                                             AS rate,
       ROUND(AVG(f.value) OVER (PARTITION BY f.country_code ORDER BY f.year
                                ROWS BETWEEN 2 PRECEDING AND CURRENT ROW), 2) AS moving_avg_3y,
       ROUND(f.value - LAG(f.value) OVER (PARTITION BY f.country_code
                                          ORDER BY f.year), 2)              AS yoy_change
FROM fact_mh_indicator f
JOIN dim_country c ON c.country_code = f.country_code
WHERE f.indicator_code = 'MH_12'
ORDER BY c.country_name, f.year;


-- ---------------------------------------------------------------------------
-- Q8. Data-coverage scorecard and composite capacity index
-- Uses the wide mart to show which countries report which indicators, and
-- builds a simple capacity index: each capacity metric is divided by the
-- USA value, capped at 1.0 (so one outlying metric such as Ghana's count of
-- small outpatient facilities cannot dominate), and averaged over the
-- metrics the country reports. USA = 100.
-- ---------------------------------------------------------------------------
WITH usa AS (
    SELECT psychiatrists_per_100k                        AS u_psych,
           beds_mental_hospitals_per_100k                AS u_beds,
           mental_health_outpatient_facilities_per_100k  AS u_out
    FROM mart_country_profile
    WHERE country_code = 'USA'
)
SELECT p.country_name,
       p.sub_region,
       p.indicators_reported,
       CASE WHEN p.psychiatrists_per_100k IS NULL THEN 'missing' ELSE 'ok' END AS workforce_data,
       ROUND(100.0 * (
             COALESCE(MIN(p.psychiatrists_per_100k / u.u_psych, 1.0), 0)
           + COALESCE(MIN(p.beds_mental_hospitals_per_100k / u.u_beds, 1.0), 0)
           + COALESCE(MIN(p.mental_health_outpatient_facilities_per_100k / u.u_out, 1.0), 0)
       ) / NULLIF(
             (p.psychiatrists_per_100k IS NOT NULL)
           + (p.beds_mental_hospitals_per_100k IS NOT NULL)
           + (p.mental_health_outpatient_facilities_per_100k IS NOT NULL), 0), 1)
                                                         AS capacity_index_usa_100
FROM mart_country_profile p
CROSS JOIN usa u
ORDER BY capacity_index_usa_100 DESC NULLS LAST;
