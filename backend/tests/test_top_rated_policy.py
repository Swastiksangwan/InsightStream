"""Synthetic PostgreSQL regressions for Policy C. All mutations use db_session."""

from datetime import date
from hashlib import sha256

import pytest
from sqlalchemy import text

from app.services import content_service as service
from app.services.insight_summary_service import rating_context


@pytest.fixture
def cohort(db_session):
    # Keep seed titles in discovery but isolate the scored pool, even if
    # future fixtures add higher scores. The session rolls this back.
    db_session.execute(text("UPDATE content_ratings SET vote_count = NULL"))
    return db_session


def movie(db, title, year=None):
    return db.execute(
        text("""
            INSERT INTO content (title, year, content_type, poster_url)
            VALUES (:title, :year, 'movie', 'fixture.jpg') RETURNING id
        """),
        {"title": title, "year": year},
    ).scalar_one()


def rate(db, cid, score, votes=50, source="tmdb"):
    db.execute(
        text("""
            INSERT INTO content_ratings (content_id, rating_source_id, normalized_score, vote_count)
            SELECT :cid, id, :score, :votes FROM rating_sources WHERE source_name=:source
            ON CONFLICT (content_id, rating_source_id) DO UPDATE
            SET normalized_score=EXCLUDED.normalized_score, vote_count=EXCLUDED.vote_count
        """),
        {"cid": cid, "source": source, "score": score, "votes": votes},
    )


def lists(db, **params):
    return (
        service.get_top_rated_content_service(db, **params)["items"],
        service.get_discover_content_service(db, sort_by="top_rated", **params)["items"],
    )


def ids(items):
    return [item["id"] for item in items]


def all_cards(db, *, discover=False, size=100, **filters):
    fetch = service.get_top_rated_content_service
    if discover:
        fetch = service.get_discover_content_service
        filters["sort_by"] = "top_rated"
    items = []
    total = None
    while total is None or len(items) < total:
        page = fetch(db, limit=size, offset=len(items), **filters)
        if total is None:
            total = page["total"]
        assert page["total"] == total
        assert len(page["items"]) == min(size, total - len(items))
        items.extend(page["items"])
    assert len(set(ids(items))) == total
    return items


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("pairs,expected", [
    ([("60.20", "1"), ("88.60", "3")], 82),
    ([("60.08", "0.6"), ("66.13", "0.4")], 63),
])
def test_numeric_half_up_detail_and_summary(db_session, pairs, expected, reverse):
    db = db_session
    cid = movie(db, "Half point")
    ordered = pairs[::-1] if reverse else pairs
    for name, (score, weight) in zip(("first", "second"), ordered):
        db.execute(text("""
            INSERT INTO rating_sources (source_name, display_name, source_category, weight)
            VALUES (:name, :name, 'audience', :weight)
        """), {"name": name, "weight": weight})
        rate(db, cid, score, 100, name)

    for discover in (False, True):
        card = next(r for r in all_cards(db, discover=discover) if r["id"] == cid)
        assert (card["unified_score"], card["scoring_source_count"]) == (expected, 2)
    detail = service.get_content_details_service(cid, db)
    ratings = detail["ratings"]
    assert [r["normalized_score"] for r in ratings["sources"]] == [float(s) for s, _ in ordered]
    assert all(type(r["normalized_score"]) is float for r in ratings["sources"])
    assert ratings["scoring_source_count"] == 2
    assert ratings["unified_score"] == expected
    assert type(ratings["unified_score"]) is int
    assert any(f"{expected}/100 from 2 scoring sources" in signal["value"]
               for signal in detail["insight_summary"]["key_signals"])


def test_exact_mean_precedes_active_count_year_and_eligible_count(cohort):
    db = cohort
    higher = movie(db, "Older", 1990)
    lower = movie(db, "Newer", 2020)
    rate(db, higher, "91.49")
    rate(db, lower, "90.50")
    rate(db, lower, "91.00", source="imdb")
    rate(db, lower, "99.00", source="letterboxd")

    for items in lists(db, limit=2):
        assert ids(items) == [higher, lower]
        assert [item["unified_score"] for item in items] == [91, 91]
        assert all(type(item["unified_score"]) is int for item in items)
        assert [item["source_count"] for item in items] == [1, 3]
        assert [item["scoring_source_count"] for item in items] == [1, 2]


def test_exact_ties_filters_and_page_boundaries(cohort, top_pools):
    db = cohort
    first = movie(db, "Same", 2020)
    second = movie(db, "Same", 2020)
    third = movie(db, "Same", 2020)
    accented = movie(db, "Àlpha", 2020)
    lower_case = movie(db, "alpha", 2020)
    unknown_year = movie(db, "First alphabetically")
    older = movie(db, "Older", 1990)
    two_sources = movie(db, "Two sources")
    selected = [first, second, third, accented, lower_case, unknown_year, older, two_sources]
    for cid in reversed(selected):
        rate(db, cid, 94)
    rate(db, two_sources, 94, source="imdb")

    # Ask PostgreSQL for the fixture's title collation independently of the service.
    by_title = db.execute(
        text("SELECT id FROM content WHERE id = ANY(:ids) ORDER BY title, id"),
        {"ids": selected[:5]},
    ).scalars().all()
    expected = [two_sources, *by_title, older, unknown_year]
    assert [cid for cid in expected if cid in selected[:3]] == [first, second, third]
    # Test the complete SQL order independently of daily membership.
    for day in range(1, 8):
        when = date(2026, 1, day)
        visible = home_top(db, when, 4)
        assert top_pools[-1] == expected
        assert visible == rotated(expected, when, 4)
    for kind in (None, "movie"):
        for discover in (False, True):
            full = all_cards(db, discover=discover, content_type=kind)
            assert ids(full)[:len(expected)] == expected
            for size in (1, 2, 3, 8, 12):
                assert all_cards(db, discover=discover, size=size, content_type=kind) == full

    db.execute(text("""
        INSERT INTO content_genres (content_id, genre_id)
        SELECT c.id, g.id FROM content c CROSS JOIN genres g
        WHERE c.id = ANY(:ids) AND g.name = 'Drama'
    """), {"ids": selected})
    filtered = all_cards(db, discover=True, genre="Drama", content_type="movie")
    assert ids(filtered)[:len(expected)] == expected


def test_page_membership_and_pool_cutoffs_beyond_100(cohort, top_pools):
    db = cohort
    # A separate leader and a tied run spanning the 40 and 100 pool limits.
    leader = movie(db, "Leader")
    rate(db, leader, 99)
    tied = [movie(db, "Identical", 2019) for _ in range(107)]
    for cid in reversed(tied):
        rate(db, cid, "85.50")
    unknown = movie(db, "A")
    rate(db, unknown, "85.50")
    movie(db, "No sources")
    rate(db, movie(db, "Insufficient", 2030), 100, 49)
    scored = [leader, *tied, unknown]
    tail = db.execute(text("""
        SELECT id FROM content WHERE NOT (id = ANY(:scored))
        ORDER BY year DESC NULLS LAST, title, id
    """), {"scored": scored}).scalars().all()

    for discover, expected in [(False, scored), (True, scored + tail)]:
        for size in (12, 40, 100):
            cards = all_cards(db, discover=discover, size=size)
            assert len(cards) == len(expected)
            for start in range(0, len(expected), size):
                actual = ids(cards[start:start + size])
                page = expected[start:start + size]
                assert set(actual) == set(page)
                assert actual == page
            assert all(r["unified_score"] is None for r in cards[len(scored):])

    for size, cap in [(8, 40), (20, 100)]:
        for day in (date(2026, 1, 4), date(2026, 1, 5)):
            visible = home_top(db, day, size)
            assert top_pools[-1] == scored[:cap]
            assert visible == rotated(scored[:cap], day, size)


def test_vote_gates_display_boundaries_and_unscored_tail(cohort):
    db = cohort
    low = movie(db, "Below gate")
    high = movie(db, "Above gate")
    empty = movie(db, "No rows", 2030)
    missing = movie(db, "Missing score", 2010)
    zero = movie(db, "Zero")
    rate(db, low, "69.95", 50)
    rate(db, low, 70, 51, "imdb")
    rate(db, high, 79, 51)
    rate(db, high, 80, 50, "imdb")
    rate(db, missing, None, 51)
    rate(db, missing, 99, None, "imdb")
    rate(db, zero, 0, 50)
    top, discover = all_cards(db), all_cards(db, discover=True)
    assert ids(top)[-1] == zero
    assert top[-1]["unified_score"] == service.get_detail_ratings(db, zero)["unified_score"] == 0
    assert ids(discover).index(empty) < ids(discover).index(missing)
    for cid in (empty, missing):
        assert cid not in ids(top)
        assert next(r for r in discover if r["id"] == cid)["unified_score"] is None
    for cid, score, strength in [(low, 70, "Positive"), (high, 80, "Strong")]:
        detail = service.get_detail_ratings(db, cid)
        assert detail["unified_score"] == score
        assert detail["scoring_source_count"] == 2
        assert rating_context(detail)["strength"] == strength
        assert next(r for r in top if r["id"] == cid)["unified_score"] == score
    # All eligible rows fit the rail with this fixture.
    rail = home_top(db, date(2026, 1, 5), 20)
    assert low in rail and high in rail and zero not in rail

    rate(db, empty, 99, source="letterboxd")
    assert ids(all_cards(db, discover=True)) == ids(discover)
    assert service.get_detail_ratings(db, empty)["scoring_source_count"] == 0


@pytest.mark.parametrize("active,votes,weight", [
    (False, 51, 3), (True, 49, 3), (True, None, 3), (True, 51, None), (True, 51, 0),
])
def test_non_contributing_source_cannot_win_tie(cohort, active, votes, weight):
    db = cohort
    newer = movie(db, "Newer", 2020)
    older = movie(db, "Older", 2010)
    for cid in (newer, older):
        rate(db, cid, 90)
    db.execute(text("""
        INSERT INTO rating_sources (source_name, display_name, source_category, weight, is_active)
        VALUES ('extra', 'Extra', 'critic', :weight, :active)
    """), {"active": active, "weight": weight})
    rate(db, older, 100, votes, "extra")
    detail = service.get_detail_ratings(db, older)
    assert detail["scoring_source_count"] == 1
    assert detail["source_count"] == 1 + int(active)
    assert detail["unified_score"] == 90
    for items in lists(db, limit=2):
        assert ids(items) == [newer, older]
        assert items[1]["source_count"] == 1 + int(active)
        assert items[1]["scoring_source_count"] == 1
        assert items[1]["unified_score"] == 90


@pytest.fixture
def top_pools(monkeypatch):
    pools = []
    fetch = service.fetch_home_candidates

    def capture(*args, **kwargs):
        rows = fetch(*args, **kwargs)
        if kwargs["order_by"] == service.TOP_RATED_ORDER_BY:
            pools.append(ids(rows))
        return rows

    monkeypatch.setattr(service, "fetch_home_candidates", capture)
    return pools


def home_top(db, day, size):
    home = service.get_home_content_service(db, limit_per_section=size, reference_date=day)
    section = next(s for s in home["sections"] if s["section_id"] == "top_rated")
    assert all("exact_score" not in r and "sort_scoring_count" not in r for r in section["items"])
    return ids(section["items"])


def rotated(pool, day, size):
    def seed(cid):
        value = f"{day.isoformat()}:top_rated:{cid}".encode()
        return sha256(value).digest()[:8], cid

    selected = set(sorted(pool, key=seed)[:size])
    return [cid for cid in pool if cid in selected]


def test_optional_source_never_changes_cutoff_pages_or_rotation(cohort, top_pools):
    db = cohort
    # 39 distinct means sharing a badge, then two identical rows across the cap.
    leaders = [movie(db, f"Title {i:02}", 2000 + i) for i in range(39)]
    for i, cid in enumerate(leaders):
        rate(db, cid, f"95.{49 - i:02}")
    inside = movie(db, "Cutoff", 2000)
    outside = movie(db, "Cutoff", 2000)
    for cid in (outside, inside):
        rate(db, cid, 95)
    expected = leaders + [inside, outside]
    for i in range(9):
        rate(db, movie(db, f"Below cutoff {i}"), 90)
    recent = service.get_discover_content_service(db, sort_by="recent", limit=100)
    prior = {}
    for score in (None, 10, 100, None):
        if score is not None:
            rate(db, outside, score, 500, "letterboxd")
        else:
            db.execute(text("""
                DELETE FROM content_ratings WHERE content_id=:cid
                AND rating_source_id=(SELECT id FROM rating_sources WHERE source_name='letterboxd')
            """), {"cid": outside})
        for items in lists(db, limit=2, offset=39):
            assert ids(items) == [inside, outside]
            assert items[1]["unified_score"] == 95
            assert items[1]["scoring_source_count"] == 1
            assert items[1]["source_count"] == 1 + int(score is not None)
            assert "exact_score" not in items[1] and "sort_scoring_count" not in items[1]
        assert service.get_discover_content_service(db, sort_by="recent", limit=100) == recent
        for day in (date(2026, 1, 4), date(2026, 1, 5)):
            for size in (4, 8, 10):
                visible = home_top(db, day, size)
                pool = top_pools[-1]
                assert len(pool) == max(40, size * 5)
                assert pool[:len(expected)] == expected[:len(pool)]
                assert visible == rotated(pool, day, size)
                assert prior.setdefault((day, size), (pool, visible)) == (pool, visible)


def test_nonuniform_weight_uses_numeric_mean(cohort):
    db = cohort
    db.execute(text("""
        INSERT INTO rating_sources (source_name, display_name, source_category, weight)
        VALUES ('weighted', 'Weighted', 'audience', 3)
    """))
    weighted = movie(db, "Weighted", 2000)
    single = movie(db, "Single", 2020)
    rate(db, weighted, 90)
    rate(db, weighted, 92, source="weighted")
    rate(db, single, "91.49")
    for items in lists(db, limit=2):
        assert ids(items) == [weighted, single]
        assert [r["unified_score"] for r in items] == [92, 91]


def test_refresh_transition_and_poster_requirement(cohort, top_pools):
    db = cohort
    target = movie(db, "Refreshed", 2020)
    peer = movie(db, "Reference", 2021)
    rate(db, peer, "80.25")
    hidden = movie(db, "No poster")
    db.execute(text("UPDATE content SET poster_url = NULL WHERE id = :id"), {"id": hidden})
    rate(db, hidden, 100)

    def check(score, active, eligible, order):
        top = all_cards(db)
        discovery = all_cards(db, discover=True)
        assert ids(top) == [hidden, *order]
        assert ids(discovery)[:len(top)] == ids(top)
        detail = service.get_detail_ratings(db, target)
        for card in [detail, *[r for r in top + discovery if r["id"] == target]]:
            assert card["unified_score"] == score
            assert (card["source_count"] or 0) == active
            assert (card["scoring_source_count"] or 0) == eligible
        assert ids(discovery).count(target) == 1
        assert home_top(db, date(2026, 1, 5), 8) == order
        assert top_pools[-1] == order

    check(None, 0, 0, [peer])
    rate(db, target, 80, 49)
    check(None, 1, 0, [peer])
    rate(db, target, 80, 50)
    check(80, 1, 1, [peer, target])
    rate(db, target, 100, 500, "letterboxd")
    check(80, 2, 1, [peer, target])
    rate(db, target, "80.20", 50, "imdb")
    check(80, 3, 2, [peer, target])
    rate(db, target, "80.80", 50, "imdb")
    check(80, 3, 2, [target, peer])
    rate(db, target, "80.80", 49, "imdb")
    check(80, 3, 1, [peer, target])
    rate(db, target, 80, 49)
    check(None, 3, 0, [peer])


def test_top_order_is_scoped_to_top_rail(db_session, monkeypatch):
    # The weekly and platform queries must keep their own pool keys, and
    # rotating Top Rated must not evict shared titles from other sections.
    db = db_session
    day = date(2026, 1, 5)

    def other_sections():
        home = service.get_home_content_service(db, limit_per_section=8, reference_date=day)
        return [section for section in home["sections"] if section["section_id"] != "top_rated"]

    before = other_sections()
    monkeypatch.setattr(service, "TOP_RATED_ORDER_BY", "ORDER BY c.id DESC")
    assert other_sections() == before
