from saidwhen import search


def test_build_filter_empty():
    assert search._build_lance_filter() is None


def test_build_filter_with_after_and_before():
    f = search._build_lance_filter(after=1000.0, before=2000.0)
    assert "start_date_unix >=" in f
    assert "end_date_unix <" in f
    assert "1000.0" in f
    assert "2000.0" in f


def test_build_filter_rejects_nan():
    assert search._build_lance_filter(after=float("nan")) is None


def test_build_filter_rejects_infinity():
    assert search._build_lance_filter(before=float("inf")) is None


def test_build_filter_coerces_int():
    f = search._build_lance_filter(after=1234)
    assert f is not None
    assert "start_date_unix >=" in f


def test_semantic_date_filter_excludes_boundary_straddling_chunks():
    filter_sql = search._build_lance_filter(after=1000.0, before=2000.0)

    assert filter_sql == "start_date_unix >= 1000.0 AND end_date_unix < 2000.0"
