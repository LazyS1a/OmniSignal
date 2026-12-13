"""Lexical retrieval only. Terms never determine novelty or a method's identity."""

from ..inspiration_methods import tokens


def fields(doc):
    bounds = tokens(" ".join(doc["applies_when"] + doc["fails_when"]))
    return (
        bounds
        | tokens(
            " ".join(
                [doc["problem"], doc["principle"], doc["design_move"]["keep"], *doc["design_move"]["vary"]]
            )
        ),
        bounds,
    )


def index_version(db, lane, mid, doc):
    all_terms, _ = fields(doc)
    db.execute("DELETE FROM em_lookup WHERE method=?", (mid,))
    db.executemany(
        "INSERT INTO em_lookup VALUES(?,?,?,?)", ((lane, t, mid, len(all_terms)) for t in all_terms)
    )


def ranked(db, lane, terms):
    terms = sorted(terms)[:400]
    if not terms:
        return db.execute(
            "SELECT id AS method FROM em_methods WHERE lane=? AND lifecycle='active' ORDER BY id", (lane,)
        )
    placeholders = ",".join("?" for _ in terms)
    return db.execute(
        f"""SELECT t.method, 2.0*count(*) / (? + t.width) AS score FROM em_lookup t
        JOIN em_methods m ON m.id=t.method WHERE t.lane=? AND m.lifecycle='active'
        AND t.term IN ({placeholders}) GROUP BY t.method ORDER BY score DESC,t.method""",
        (len(terms), lane, *terms),
    )
