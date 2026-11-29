-- A1: Resolve user and device identities using a recursive CTE in SQLite.
-- Policy: users, devices, device_links and account_merges form one undirected graph (rule R2).
-- Each connected group resolves to its smallest user_id that was never merged away.
-- If every user in the group was merged away (a cycle), the smallest user_id wins.
-- A device with no link to any user has final_user_id NULL; rejected alternative: dropping the row.
-- Rejected alternative for the survivor: "latest merge wins" has no answer inside a cycle.

DROP TABLE IF EXISTS identity_map;

CREATE TABLE identity_map AS
WITH RECURSIVE

-- Prefix ids so user 101 and device 101 are different nodes in the graph.
nodes(id_type, any_id, node) AS (
    SELECT 'user', user_id, 'u:' || user_id FROM users
    UNION ALL
    SELECT 'device', device_id, 'd:' || device_id FROM devices
),

-- All three sources of identity relationships. Joins keep only edges whose ends exist,
-- so a reference to a missing user cannot create a node that is not in `nodes`.
relationships(a, b) AS (
    SELECT 'u:' || m.old_user_id, 'u:' || m.new_user_id
    FROM account_merges m
    JOIN users o ON o.user_id = m.old_user_id
    JOIN users n ON n.user_id = m.new_user_id
    UNION
    SELECT 'd:' || l.device_id, 'u:' || l.user_id
    FROM device_links l
    JOIN devices d ON d.device_id = l.device_id
    JOIN users u ON u.user_id = l.user_id
    UNION
    SELECT 'd:' || d.device_id, 'u:' || d.user_id
    FROM devices d
    JOIN users u ON u.user_id = d.user_id
),

-- Connectivity has no direction, even though merges do.
edges(a, b) AS (
    SELECT a, b FROM relationships
    UNION
    SELECT b, a FROM relationships
),

-- reach(start_node, member): member can be reached from start_node.
-- UNION (not UNION ALL) drops repeated pairs, so a cycle stops growing once every pair is found.
-- Large connected groups increase traversal cost quadratically.
reach(start_node, member) AS (
    SELECT node, node FROM nodes
    UNION
    SELECT r.start_node, e.b FROM reach r JOIN edges e ON e.a = r.member
),

merged_away AS (
    SELECT DISTINCT m.old_user_id AS user_id
    FROM account_merges m
    JOIN users o ON o.user_id = m.old_user_id
    JOIN users n ON n.user_id = m.new_user_id
),

-- Prefer the smallest user never merged away; otherwise the smallest user in the group.
-- A group with no user at all (a lone unlinked device) stays NULL.
resolved AS (
    SELECT
        r.start_node,
        COALESCE(
            MIN(CASE WHEN n.id_type = 'user' AND m.user_id IS NULL THEN n.any_id END),
            MIN(CASE WHEN n.id_type = 'user' THEN n.any_id END)
        ) AS final_user_id
    FROM reach r
    JOIN nodes n ON n.node = r.member
    LEFT JOIN merged_away m ON n.id_type = 'user' AND m.user_id = n.any_id
    GROUP BY r.start_node
)

SELECT n.any_id, n.id_type, r.final_user_id
FROM nodes n
JOIN resolved r ON r.start_node = n.node;