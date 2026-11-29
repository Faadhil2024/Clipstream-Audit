"""identity_reference.py: independent Python reference implementation for validating A1's SQL identity map.

Run from the project root:  python src/identity_reference.py
Writes data/identity_reference.csv with the same columns A1 must output: any_id, id_type, final_user_id.

Policy (goes in ASSUMPTIONS.md): accounts joined by merges form one group. The final account is the one
that was never merged away. If every account in the group was merged away (a cycle), it is the smallest
user_id. Smallest id is our pick: it is deterministic and easy to explain, unlike "latest merge".


Known limit: groups come from account_merges only. Two accounts that share a device without a merge
are not joined. The assert in main() fails loudly if that happens; extend this file and pick a rule
for which account survives at the same time.
"""
import csv
import sqlite3

DB = "data/clipstream.db"
OUT = "data/identity_answer_key.csv"


def final_accounts(con):
    """Return {user_id: final_user_id} for every user that appears in a merge."""
    merges = con.execute("SELECT old_user_id, new_user_id FROM account_merges").fetchall()
    parent = {}

    def find(x):  # union-find root; this is what makes cycles harmless
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for old, new in merges:
        parent[find(old)] = find(new)

    groups = {}
    for user in {u for pair in merges for u in pair}:
        groups.setdefault(find(user), set()).add(user)

    merged_away = {old for old, _ in merges}
    final = {}
    for group in groups.values():
        survivors = group - merged_away  # empty exactly when the group is a cycle
        target = min(survivors or group)
        final.update({user: target for user in group})
    return final


def main():
    con = sqlite3.connect(DB)
    final = final_accounts(con)
    rows = [(uid, "user", final.get(uid, uid)) for (uid,) in con.execute("SELECT user_id FROM users")]

    # A device can link to two users (login plus merge); both must land in the same group.
    device_final = {}
    for device_id, uid in con.execute("SELECT device_id, user_id FROM device_links"):
        device_final.setdefault(device_id, set()).add(final.get(uid, uid))
    assert all(len(v) == 1 for v in device_final.values()), "a device resolves to two final accounts"
    con.close()
    
    rows += [(d, "device", next(iter(v))) for d, v in sorted(device_final.items())]

    with open(OUT, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["any_id", "id_type", "final_user_id"])
        writer.writerows(rows)

    print("rows:", len(rows))
    print("users remapped:", sum(
    1 for uid, id_type, final_uid in rows
    if id_type == "user" and uid != final_uid))
    print("merge groups:", len(set(final.values())))


if __name__ == "__main__":
    main()