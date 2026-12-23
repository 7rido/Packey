"""Reading carrier prose: the one place that decides whether text claims a
delivery. Shared by the USPS API/Web Tools mapper and the browser parsers.

It matters more than any other status because Delivered is terminal: the package
stops being checked and the owner is told it is on the porch. A bare search for
the word read "could not be delivered", "has not yet been delivered" and "will
be delivered soon" as deliveries.
"""
import re

# A negation or a prediction shortly before the word, within the same clause
# (punctuation and line breaks end it).
_NOT_YET = re.compile(
    r"(?:\b(?:not|never|be|being)\b|n't)"
    r"[\w \t]{0,25}?\bdelivered\b")
# "Delivered by the expected delivery date" is USPS's in-transit banner.
_PREDICTION = re.compile(
    r"\bdelivered by the (?:expected|scheduled|estimated) delivery")


def says_delivered(text: str) -> bool:
    """True when the text says the delivery HAPPENED. When in doubt it says no:
    a missed delivery is read again next cycle, a false one is never revisited.
    """
    low = (text or "").lower().replace("\u2019", "'")
    low = _PREDICTION.sub(" ", _NOT_YET.sub(" ", low))
    return re.search(r"\bdelivered\b", low) is not None
