-- A7: Calculate net USD revenue by country and local purchase day.
-- Refunds and chargebacks are attributed to the original order's
-- local day and converted using that day's exchange rate.

DROP TABLE IF EXISTS revenue_entries;

CREATE TABLE revenue_entries AS

WITH original_orders AS (
    SELECT
        p.row_id,
        p.order_id,
        p.user_id,
        i.final_user_id,
        p.amount,
        p.currency,
        p.created_ts,
        u.country,

        -- Purchases have no timezone offset. Use the original
        -- buyer's country as a proxy for their purchase timezone.
        DATE(
            p.created_ts,
            CASE u.country
                WHEN 'MY' THEN '+480 minutes'
                WHEN 'ID' THEN '+420 minutes'
                WHEN 'BR' THEN '-180 minutes'
                WHEN 'UK' THEN '+0 minutes'
                WHEN 'US' THEN
                    CASE
                        WHEN UNIXEPOCH(p.created_ts) >=
                             UNIXEPOCH('2026-03-08 07:00:00')
                        THEN '-240 minutes'
                        ELSE '-300 minutes'
                    END
            END
        ) AS local_day

    FROM purchases p

    JOIN users u
        ON p.user_id = u.user_id

    JOIN identity_map i
        ON i.any_id = p.user_id
        AND i.id_type = 'user'

    LEFT JOIN bot_users b
        ON b.final_user_id = i.final_user_id

    WHERE p.status = 'paid'
      AND i.final_user_id IS NOT NULL
      AND b.final_user_id IS NULL
),

transactions AS (
    SELECT
        row_id,
        order_id,
        order_id AS original_order_id,
        final_user_id,
        country,
        local_day,
        currency,
        'paid' AS status,
        amount AS signed_amount

    FROM original_orders

    UNION ALL

    SELECT
        r.row_id,
        r.order_id,
        p.order_id AS original_order_id,
        p.final_user_id,
        p.country,
        p.local_day,
        p.currency,
        r.status,

        -- Reversal amounts are positive in the raw database.
        -- Convert them to negative contributions to revenue.
        -r.amount AS signed_amount

    FROM purchases r

    JOIN original_orders p
        ON r.ref_order_id = p.order_id

    WHERE r.status IN ('refund', 'chargeback')
      AND r.user_id = p.user_id
      AND r.currency = p.currency
      AND UNIXEPOCH(r.created_ts) >= UNIXEPOCH(p.created_ts)
)

SELECT
    t.*,
    f.usd_rate,

    t.signed_amount * f.usd_rate AS revenue_usd

FROM transactions t

LEFT JOIN fx_rates f
    ON f.date = t.local_day
    AND f.currency = t.currency

WHERE t.local_day BETWEEN '2026-03-01' AND '2026-03-28';


DROP TABLE IF EXISTS a7_net_revenue;

CREATE TABLE a7_net_revenue AS

WITH RECURSIVE calendar(local_day) AS (
    SELECT '2026-03-01'

    UNION ALL

    SELECT DATE(local_day, '+1 day')
    FROM calendar
    WHERE local_day < '2026-03-28'
),

countries AS (
    SELECT DISTINCT country
    FROM users
),

daily_revenue AS (
    SELECT
        country,
        local_day,

        SUM(
            CASE WHEN status = 'paid'
                 THEN revenue_usd ELSE 0 END
        ) AS gross_revenue_usd,

        SUM(
            CASE WHEN status = 'refund'
                 THEN -revenue_usd ELSE 0 END
        ) AS refunds_usd,

        SUM(
            CASE WHEN status = 'chargeback'
                 THEN -revenue_usd ELSE 0 END
        ) AS chargebacks_usd,

        SUM(revenue_usd) AS net_revenue_usd

    FROM revenue_entries

    GROUP BY country, local_day
)

SELECT
    c.country,
    d.local_day,

    COALESCE(r.gross_revenue_usd, 0)
        AS gross_revenue_usd,

    COALESCE(r.refunds_usd, 0)
        AS refunds_usd,

    COALESCE(r.chargebacks_usd, 0)
        AS chargebacks_usd,

    COALESCE(r.net_revenue_usd, 0)
        AS net_revenue_usd

FROM countries c

CROSS JOIN calendar d

LEFT JOIN daily_revenue r
    ON r.country = c.country
    AND r.local_day = d.local_day

ORDER BY c.country, d.local_day;


-- Independent reconciliation:
-- Instead of converting individual signed transactions to USD,
-- subtract reversals from each original order in local currency,
-- then convert the resulting net order amount once.

DROP TABLE IF EXISTS a7_revenue_control;

CREATE TABLE a7_revenue_control AS

WITH net_orders AS (
    SELECT
        p.order_id,
        p.currency,

        p.amount - COALESCE(SUM(r.amount), 0)
            AS net_local_amount,

        DATE(
            p.created_ts,
            CASE u.country
                WHEN 'MY' THEN '+480 minutes'
                WHEN 'ID' THEN '+420 minutes'
                WHEN 'BR' THEN '-180 minutes'
                WHEN 'UK' THEN '+0 minutes'
                WHEN 'US' THEN
                    CASE
                        WHEN UNIXEPOCH(p.created_ts) >=
                             UNIXEPOCH('2026-03-08 07:00:00')
                        THEN '-240 minutes'
                        ELSE '-300 minutes'
                    END
            END
        ) AS local_day

    FROM purchases p

    JOIN users u
        ON u.user_id = p.user_id

    JOIN identity_map i
        ON i.any_id = p.user_id
        AND i.id_type = 'user'

    LEFT JOIN purchases r
        ON r.ref_order_id = p.order_id
        AND r.status IN ('refund', 'chargeback')
        AND r.user_id = p.user_id
        AND r.currency = p.currency
        AND UNIXEPOCH(r.created_ts) >= UNIXEPOCH(p.created_ts)

    WHERE p.status = 'paid'
      AND i.final_user_id IS NOT NULL
      AND NOT EXISTS (
          SELECT 1
          FROM bot_users b
          WHERE b.final_user_id = i.final_user_id
      )

    GROUP BY p.order_id
),

control_total AS (
    SELECT
        SUM(n.net_local_amount * f.usd_rate)
            AS independent_total_usd

    FROM net_orders n

    JOIN fx_rates f
        ON f.date = n.local_day
        AND f.currency = n.currency

    WHERE n.local_day BETWEEN '2026-03-01' AND '2026-03-28'
),

reported_total AS (
    SELECT
        SUM(net_revenue_usd) AS reported_total_usd

    FROM a7_net_revenue
)

SELECT
    r.reported_total_usd,
    c.independent_total_usd,

    ABS(
        r.reported_total_usd - c.independent_total_usd
    ) AS difference_usd,

    CASE
        WHEN ABS(
            r.reported_total_usd - c.independent_total_usd
        ) < 0.000001
        THEN 1
        ELSE 0
    END AS reconciled

FROM reported_total r

CROSS JOIN control_total c;


SELECT * FROM a7_net_revenue
ORDER BY country, local_day;

SELECT * FROM a7_revenue_control;