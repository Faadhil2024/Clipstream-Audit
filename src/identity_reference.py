"""identity_reference.py: independent Python reference implementation for validating A1's SQL identity map.

Run from the project root:  python src/identity_reference.py
Writes data/identity_reference.csv with the same columns A1 outputs: any_id, id_type, final_user_id.

Policy (same as sql/a1_identity_resolution.sql, goes in ASSUMPTIONS.md):
- Users and devices are nodes of one undirected graph. Edges come from account_merges,
  device_links and devices.user_id (rule R2). An edge to an id that does not exist is ignored.
- Each connected group resolves to its smallest user_id that was never merged away.
  If every user in the group was merged away (a cycle), the smallest user_id wins.
- A group with no user (a device with no link) resolves to NULL, written as an empty cell.
Smallest id is our pick: it is deterministic and easy to explain, unlike "latest merge".
"""
import csv
import sqlite3

DB = "data/clipstream.db"
OUT = "data/identity_reference.csv"


def resolve(con):
    """Return {(id_type, id): final_user_id or None} for every user and device."""
    nodes = [("user", u) for (u,) in con.execute("SELECT user_id FROM users")]
    nodes += [("device", d) for (d,) in con.execute("SELECT device_id FROM devices")]
    known = set(nodes)
    parent = {n: n for n in nodes}

    def find(x):  # union-find root; this is what makes cycles harmless
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def link(a, b):
        if a in known and b in known:
            parent[find(a)] = find(b)

    merges = con.execute("SELECT old_user_id, new_user_id FROM account_merges").fetchall()
    for old, new in merges:
        link(("user", old), ("user", new))
    for device_id, user_id in con.execute("SELECT device_id, user_id FROM device_links"):
        link(("device", device_id), ("user", user_id))
    for device_id, user_id in con.execute("SELECT device_id, user_id FROM devices WHERE user_id IS NOT NULL"):
        link(("device", device_id), ("user", user_id))

    merged_away = {old for old, new in merges if ("user", old) in known and ("user", new) in known}
    users_in = {}  # group root -> user ids in that group
    for kind, i in nodes:
        if kind == "user":
            users_in.setdefault(find((kind, i)), []).append(i)

    final = {}
    for node in nodes:
        members = users_in.get(find(node))
        if not members:
            final[node] = None
            continue
        survivors = [u for u in members if u not in merged_away]  # No survivors when every account in the group has been merged away.
        final[node] = min(survivors or members)
    return final


def main():
    con = sqlite3.connect(DB)
    final = resolve(con)
    con.close()

    rows = [(i, kind, final_user) for (kind, i), final_user in final.items()]
    with open(OUT, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["any_id", "id_type", "final_user_id"])
        writer.writerows(rows)

    print("rows:", len(rows))
    print("users remapped:", sum(
        1 for uid, id_type, final_uid in rows
        if id_type == "user" and uid != final_uid
    ))
    # Count distinct final accounts that have other users mapped to them.
    print("groups with 2+ users:", len({
        final_uid for uid, id_type, final_uid in rows
        if id_type == "user" and uid != final_uid
    }))
    print("devices with no account:", sum(1 for _, id_type, final_uid in rows if id_type == "device" and final_uid is None))


if __name__ == "__main__":
    main()