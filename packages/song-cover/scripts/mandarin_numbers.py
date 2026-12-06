"""Read common written numbers as Mandarin for lyric alignment."""
import re


DIGITS = "零一二三四五六七八九"
FULLWIDTH = str.maketrans("０１２３４５６７８９．％－", "0123456789.%-")
NUMBER = re.compile(
    r"(?<![A-Za-z0-9_.+\-/])(?<![0-9],)(?P<minus>-?)(?P<whole>[0-9]{1,4})"
    r"(?:\.(?P<fraction>[0-9]+))?(?P<percent>%?)(?![A-Za-z0-9_%+\-/]|[.,][0-9])"
)


def digit_reading(digits):
    return "".join(DIGITS[int(digit)] for digit in digits)


def count_reading(digits):
    if digits.startswith("0"):
        return digit_reading(digits)
    parts = []
    zero = False
    for index, digit in enumerate(digits):
        power = len(digits) - index - 1
        if digit == "0":
            zero = True
            continue
        if zero:
            parts.append("零")
            zero = False
        if not (index == 0 and power == 1 and digit == "1"):
            parts.append(DIGITS[int(digit)])
        parts.append(("", "十", "百", "千")[power])
    return "".join(parts)


def spoken_numbers(text):
    text = text.translate(FULLWIDTH)

    def read(match):
        whole = match["whole"]
        year = len(whole) == 4 and text[match.end():].startswith("年")
        reading = digit_reading(whole) if year else count_reading(whole)
        if match["fraction"]:
            reading += "点" + digit_reading(match["fraction"])
        return ("负" if match["minus"] else "") + ("百分之" if match["percent"] else "") + reading

    return NUMBER.sub(read, text)
