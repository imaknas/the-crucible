"""How providers rank their own models (catalog/data/positioning.json) and
the reviewer the app suggests from each family (registry.REVIEWER_MODELS)."""

from app.catalog import TIERS, load_positioning
from app.registry import FAMILY_META, MODEL_REGISTRY, REVIEWER_MODELS
from app.services import arena

POSITIONING = load_positioning()
OFFERED = {m: cfg for m, cfg in MODEL_REGISTRY.items() if cfg.get("desc") != "Legacy"}


def test_every_positioned_model_is_offered_and_sourced():
    for model, p in POSITIONING.items():
        assert model in OFFERED, model
        assert p.tier in TIERS and p.says and p.source.startswith("https://"), model


def test_each_family_suggests_the_model_its_provider_ranks_first():
    families = {cfg["family"] for cfg in OFFERED.values()}
    assert set(REVIEWER_MODELS) == families
    for family, model in REVIEWER_MODELS.items():
        assert family in FAMILY_META and OFFERED[model]["family"] == family, model
        assert POSITIONING[model].tier == "top", model


def test_the_registrys_labels_agree_with_the_providers_ranking():
    # The model picker shows `desc`; it mustn't contradict the provider's page.
    label = {"top": "Flagship", "high": "Flagship", "mid": "Balanced", "fast": "Fast"}
    for model, p in POSITIONING.items():
        assert OFFERED[model]["desc"] == label[p.tier], model


def test_list_models_says_how_each_model_is_ranked_and_which_to_suggest():
    rows = {m["id"]: m for m in arena.list_models()}
    carbon, argon, sol = rows["gemini-4-carbon"], rows["gemini-4-argon"], rows["gpt-6-sol"]
    assert (carbon["tier"], carbon["recommended_reviewer"]) == ("top", True)
    assert (argon["tier"], argon["recommended_reviewer"]) == ("high", False)
    assert "Carbon" in argon["positioning"]["says"] and argon["positioning"]["source"].startswith("https://")
    # A model its provider's page doesn't describe is unranked, never guessed.
    assert (sol["tier"], sol["positioning"]) == (None, None)
