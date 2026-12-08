import pytest
import bot


@pytest.mark.parametrize("titles,year,expected", [
    (["The Batman", "Batman"], 2022, True),
    (["The Batman"], 2021, False),
    (["The Batman"], None, False),
    (["Batman Begins"], 2022, False),
    (["Batman Returns"], 2022, False),
    (["Dune: Part Two"], 2024, True),
])
def test_title_and_release_year_gate(titles, year, expected):
    score=bot._score_candidate(titles, year, 10, "The Batman" if "Batman" in " ".join(titles) else "Dune Part Two", 2022 if "Batman" in " ".join(titles) else 2024, 0)
    assert (score is not None) is expected
