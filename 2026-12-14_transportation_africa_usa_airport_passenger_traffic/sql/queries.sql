-- =====================================================================
-- Africa-USA Airport Passenger Traffic & Aviation Connectivity
-- Analytical queries for data/aviation_analytics.db (SQLite 3.25+)
--
-- Run all:   sqlite3 data/aviation_analytics.db < sql/queries.sql
-- Tables:    airports, passenger_traffic, freight_traffic,
--            country_connectivity (built by src/loading/load.py)
-- =====================================================================

.headers on
.mode column

-- ---------------------------------------------------------------------
-- Q1. Top 10 African countries by airport count, split by airport type.
--     Shows where large international hubs vs. medium regional airports
--     are concentrated on the continent.
-- ---------------------------------------------------------------------
SELECT
    iso_country,
    country_name,
    SUM(CASE WHEN type = 'large_airport'  THEN 1 ELSE 0 END) AS large_airports,
    SUM(CASE WHEN type = 'medium_airport' THEN 1 ELSE 0 END) AS medium_airports,
    SUM(scheduled_service)                                    AS with_scheduled_service,
    COUNT(*)                                                  AS total_airports
FROM airports
WHERE region = 'Africa'
GROUP BY iso_country, country_name
ORDER BY total_airports DESC, large_airports DESC
LIMIT 10;

-- ---------------------------------------------------------------------
-- Q2. Passenger traffic trends by country, 2019-2023 (pivoted by year).
-- ---------------------------------------------------------------------
SELECT
    country_code,
    country_name,
    MAX(CASE WHEN year = 2019 THEN passengers_carried END) AS pax_2019,
    MAX(CASE WHEN year = 2020 THEN passengers_carried END) AS pax_2020,
    MAX(CASE WHEN year = 2021 THEN passengers_carried END) AS pax_2021,
    MAX(CASE WHEN year = 2022 THEN passengers_carried END) AS pax_2022,
    MAX(CASE WHEN year = 2023 THEN passengers_carried END) AS pax_2023
FROM passenger_traffic
WHERE year BETWEEN 2019 AND 2023
GROUP BY country_code, country_name
ORDER BY pax_2023 DESC;

-- ---------------------------------------------------------------------
-- Q3. COVID-19 impact: passenger drop from 2019 to 2020 per country.
-- ---------------------------------------------------------------------
SELECT
    p19.country_code,
    p19.country_name,
    p19.passengers_carried                          AS pax_2019,
    p20.passengers_carried                          AS pax_2020,
    p19.passengers_carried - p20.passengers_carried AS passengers_lost,
    ROUND(100.0 * (p20.passengers_carried - p19.passengers_carried)
          / p19.passengers_carried, 1)              AS pct_change
FROM passenger_traffic AS p19
JOIN passenger_traffic AS p20
  ON p20.country_code = p19.country_code AND p20.year = 2020
WHERE p19.year = 2019
ORDER BY pct_change ASC;

-- ---------------------------------------------------------------------
-- Q4. Recovery analysis: growth from the 2020 trough to 2023, and how
--     close each country is to its 2019 pre-pandemic level.
-- ---------------------------------------------------------------------
SELECT
    p20.country_code,
    p20.country_name,
    p20.passengers_carried                                   AS pax_2020,
    p23.passengers_carried                                   AS pax_2023,
    ROUND(100.0 * (p23.passengers_carried - p20.passengers_carried)
          / p20.passengers_carried, 1)                       AS growth_2020_2023_pct,
    ROUND(100.0 * p23.index_vs_2019, 1)                      AS pct_of_2019_level,
    CASE WHEN p23.index_vs_2019 >= 1 THEN 'Fully recovered'
         WHEN p23.index_vs_2019 >= 0.8 THEN 'Near recovery'
         ELSE 'Lagging' END                                  AS recovery_status
FROM passenger_traffic AS p20
JOIN passenger_traffic AS p23
  ON p23.country_code = p20.country_code AND p23.year = 2023
WHERE p20.year = 2020
ORDER BY pct_of_2019_level DESC;

-- ---------------------------------------------------------------------
-- Q5. USA vs Africa (six focus countries combined) passenger volumes per
--     year, with the USA-to-Africa ratio as a connectivity-gap measure.
-- ---------------------------------------------------------------------
SELECT
    year,
    SUM(CASE WHEN region = 'USA'    THEN passengers_carried ELSE 0 END) AS usa_passengers,
    SUM(CASE WHEN region = 'Africa' THEN passengers_carried ELSE 0 END) AS africa6_passengers,
    ROUND(1.0 * SUM(CASE WHEN region = 'USA' THEN passengers_carried ELSE 0 END)
          / SUM(CASE WHEN region = 'Africa' THEN passengers_carried ELSE 0 END), 1)
                                                                       AS usa_to_africa_ratio
FROM passenger_traffic
GROUP BY year
ORDER BY year;

-- ---------------------------------------------------------------------
-- Q6. Window functions: year-over-year growth per country computed with
--     LAG(), plus each country's rank by growth within the year.
-- ---------------------------------------------------------------------
WITH yoy AS (
    SELECT
        country_code,
        country_name,
        year,
        passengers_carried,
        LAG(passengers_carried) OVER (
            PARTITION BY country_code ORDER BY year)          AS prev_year_pax
    FROM passenger_traffic
)
SELECT
    country_code,
    country_name,
    year,
    passengers_carried,
    prev_year_pax,
    ROUND(100.0 * (passengers_carried - prev_year_pax) / prev_year_pax, 2)
                                                              AS yoy_growth_pct,
    RANK() OVER (
        PARTITION BY year
        ORDER BY 1.0 * (passengers_carried - prev_year_pax) / prev_year_pax DESC)
                                                              AS growth_rank_in_year
FROM yoy
WHERE prev_year_pax IS NOT NULL
ORDER BY country_code, year;

-- ---------------------------------------------------------------------
-- Q7. Aviation connectivity: countries with the most large/medium
--     airports, with passengers-per-airport where World Bank data exists.
-- ---------------------------------------------------------------------
SELECT
    iso_country,
    country_name,
    region,
    total_airports,
    large_airports,
    scheduled_service_airports,
    CAST(passengers_carried AS INTEGER)     AS passengers_latest,
    CAST(passengers_per_airport AS INTEGER) AS passengers_per_airport
FROM country_connectivity
ORDER BY total_airports DESC
LIMIT 15;

-- ---------------------------------------------------------------------
-- Q8. Freight vs passenger relationship by country: averages over the
--     period, freight intensity (ton-km per passenger) and the Pearson
--     correlation between yearly freight and passenger volumes.
-- ---------------------------------------------------------------------
WITH joined AS (
    SELECT
        p.country_code,
        p.country_name,
        p.year,
        CAST(p.passengers_carried AS REAL) AS pax,
        f.freight_mtkm                     AS frt
    FROM passenger_traffic AS p
    JOIN freight_traffic   AS f
      ON f.country_code = p.country_code AND f.year = p.year
),
stats AS (
    SELECT
        country_code,
        country_name,
        COUNT(*)            AS n_years,
        AVG(pax)            AS avg_pax,
        AVG(frt)            AS avg_frt,
        AVG(pax * frt)      AS avg_xy,
        AVG(pax * pax)      AS avg_xx,
        AVG(frt * frt)      AS avg_yy
    FROM joined
    GROUP BY country_code, country_name
)
SELECT
    country_code,
    country_name,
    n_years,
    CAST(avg_pax AS INTEGER)                              AS avg_passengers,
    ROUND(avg_frt, 1)                                     AS avg_freight_mtkm,
    ROUND(avg_frt * 1000000.0 / avg_pax, 1)               AS freight_tonkm_per_passenger,
    ROUND((avg_xy - avg_pax * avg_frt)
          / (SQRT(avg_xx - avg_pax * avg_pax) * SQRT(avg_yy - avg_frt * avg_frt)), 3)
                                                          AS pearson_r
FROM stats
ORDER BY freight_tonkm_per_passenger DESC;
