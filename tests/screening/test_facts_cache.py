"""The facts cache is recomputed when the extraction changes, and only then."""
from src.screening import facts_cache


def test_cache_signature_covers_the_extraction_and_nothing_else():
    files = {f.relative_to(facts_cache.REPO_ROOT).as_posix() for f in facts_cache.extraction_sources()}
    # what the extraction runs: a change here must recompute the cache
    assert {"src/financials/facts.py", "src/financials/splits.py", "src/financials/store.py",
            "src/fetch/sec_xbrl.py", "src/screening/facts_cache.py"} <= files
    # what it never runs: a change here keeps the 1.5 GB of cache
    assert not any(f.startswith(("src/ui/", "src/portfolio/", "src/technical/", "src/macro/", "src/monitoring/",
                                 "src/scoring/", "src/study/")) for f in files)
    assert "src/deep/run.py" not in files and "src/cli.py" not in files


def test_cache_key_ignores_checkout_and_line_endings_but_not_calculation(monkeypatch, tmp_path):
    assert "paths.py" not in {p.name for p in facts_cache.extraction_sources()}
    f = tmp_path / "facts.py"
    monkeypatch.setattr(facts_cache, "extraction_sources", lambda: [f])
    def key(raw):
        f.write_bytes(raw)
        return facts_cache.code_signature.__wrapped__()
    assert key(b"x = 1\r\n") == key(b"x = 1\n") != key(b"x = 2\n")
