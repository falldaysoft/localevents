"""Search keywords: words a reader might type that a listing never says.

Search is a substring match. It cannot know that "pottery" should find the
Potter's Guild sale, or that "kids" should find a family storytime. Matching
on meaning would need a search engine or embeddings, which is far too much
machinery for a town's few hundred listings. Instead, whoever reads a listing
in (the model, the page's own schema.org data, a moderator) writes a short
list of the other words for it. Readers never see these words. They are only
matched against.

Stored as one comma-separated string. It is short and only ever matched as a
substring, so a table of tags would add joins and buy nothing.
"""

import re

# Long enough for a dozen or so phrases. Bounded so that a model told to "list
# related words" cannot paste the whole page in and turn every search into a
# match.
MAX_LENGTH = 500

_SPLIT = re.compile(r"[,;\n]+")


def clean_keywords(value):
    """Normalise to "a, b, c": lowercased, deduplicated, bounded.

    Takes a string or a list, because schema.org publishes `keywords` either
    way and an API client may send either. Whole phrases are dropped once the
    budget is spent rather than cut mid-word, because a truncated phrase
    matches searches it should not.
    """
    if isinstance(value, (list, tuple)):
        parts = [str(item) for item in value]
    else:
        parts = _SPLIT.split(str(value or ""))

    seen = []
    length = 0
    for part in parts:
        word = " ".join(part.split()).strip(" .").casefold()
        if not word or word in seen:
            continue
        added = len(word) + (2 if seen else 0)
        if length + added > MAX_LENGTH:
            break
        seen.append(word)
        length += added
    return ", ".join(seen)
