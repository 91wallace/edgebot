"""Small, deterministic sample scenario. All values and pages are synthetic."""

from .contracts import ElementKind, ElementSpec, ScenarioCatalog, SyntheticPage, SyntheticScenario, SyntheticText


def sample_catalog() -> ScenarioCatalog:
    start = SyntheticPage(
        page_id="welcome",
        title="Synthetic welcome",
        elements=(ElementSpec("continue_button", ElementKind.BUTTON, "Continue"),),
        action_targets=(("continue_button", "details"),),
    )
    details = SyntheticPage(
        page_id="details",
        title="Synthetic details",
        elements=(
            ElementSpec("display_name", ElementKind.TEXT_INPUT, "Synthetic display name"),
            ElementSpec("finish_button", ElementKind.BUTTON, "Finish"),
        ),
        action_targets=(("finish_button", "complete"),),
    )
    complete = SyntheticPage(page_id="complete", title="Synthetic complete")
    scenario = SyntheticScenario(
        scenario_id="f3_demo",
        start_page_id="welcome",
        pages=(start, details, complete),
        text_values=(("fixture_name", SyntheticText("SYNTHETIC:Candidate")),),
    )
    return ScenarioCatalog((scenario,))
