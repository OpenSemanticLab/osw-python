"""Values that render like in JavaScript.

Schema templates are rendered with Handlebars.js in the wiki form editor and with
pybars in osw-python. Where Python and JavaScript turn a value into a different
string, the same template produces a different schema.
"""

import math


def js_number_to_string(value: float) -> str:
    """String(value) in JavaScript, Number.prototype.toString with radix 10.

    Python and JavaScript both print the shortest digits that read back as the
    same number, but place the decimal point and the exponent differently, e.g.
    1e-07 against 1e-7 and 1e-05 against 0.00001.
    """
    if math.isnan(value):
        return "NaN"
    if value == 0:
        return "0"
    if value < 0:
        return "-" + js_number_to_string(-value)
    if math.isinf(value):
        return "Infinity"
    mantissa, _, exponent = repr(float(value)).partition("e")
    integer, _, fraction = mantissa.partition(".")
    digits = integer + fraction
    leading_zeros = len(digits) - len(digits.lstrip("0"))
    digits = digits.strip("0")
    # value = 0.<digits> * 10^point
    point = len(integer) + (int(exponent) if exponent else 0) - leading_zeros
    count = len(digits)
    if count <= point <= 21:
        return digits + "0" * (point - count)
    if 0 < point <= 21:
        return digits[:point] + "." + digits[point:]
    if -6 < point <= 0:
        return "0." + "0" * -point + digits
    power = point - 1
    sign = "+" if power >= 0 else "-"
    head = digits if count == 1 else digits[0] + "." + digits[1:]
    return f"{head}e{sign}{abs(power)}"


class JsFloat(float):
    """A float that renders like a JavaScript number."""

    def __str__(self):
        return js_number_to_string(self)
