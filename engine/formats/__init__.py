"""Output format registry.

A format owns the paper's section skeleton, the writing guidance for theme
sections and the merge pass, and whether an evidence appendix is included.
Adding ``academic_paper`` later means adding an entry here, not touching the
pipeline.
"""
from __future__ import annotations

BRIEFING_V1 = {
    "name": "briefing_v1",
    "label": "Structured briefing + evidence appendix",
    "include_appendix": True,
    "theme_guidance": (
        "Write ONE section of a research briefing for a technical reader.\n"
        "- 400 to 800 words of continuous prose. No bullet lists unless the content is "
        "genuinely a list (then at most five items).\n"
        "- Open with the answer to this theme's questions, then the evidence, then the limits.\n"
        "- Cite every substantive claim with the source link exactly as it appears in the "
        "research reports, in the form [[domain]](url). Never invent or alter a URL.\n"
        "- Where sources disagree, say so explicitly instead of picking one silently.\n"
        "- Where the evidence is single-sourced or thin, say that in the sentence.\n"
        "- Do not write an introduction or conclusion for the whole paper; that is the merge "
        "stage's job. Start directly with the theme's substance."
    ),
    "merge_guidance": (
        "You are writing the front matter of a research briefing from its finished theme "
        "sections. Return ONLY JSON with these string fields:\n"
        "- executive_summary: ~300 words, the whole picture, what matters and why\n"
        "- cross_theme: ~400 words on what the themes imply together that no single theme says\n"
        "- conflicts: ~250 words naming concrete disagreements between sources or themes, and "
        "which claims are single-sourced; say 'no material conflicts found' if that is true\n"
        "- open_questions: ~200 words on what is unresolved and what evidence would change "
        "the picture\n"
        "Do not repeat the theme text verbatim. No bullet lists."
    ),
}

FORMATS = {BRIEFING_V1["name"]: BRIEFING_V1}


def get(name: str) -> dict:
    if name not in FORMATS:
        raise KeyError(f"unknown format {name!r}; available: {sorted(FORMATS)}")
    return FORMATS[name]


def names() -> list[str]:
    return sorted(FORMATS)
