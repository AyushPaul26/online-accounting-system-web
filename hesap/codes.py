"""One-time codes that people copy by hand: recovery codes and invitations."""

import re
import secrets


CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32: I, L, O ve U yok


def new_code():
    """Random 80-bit code as shown to the user: XXXX-XXXX-XXXX-XXXX."""
    return "-".join("".join(secrets.choice(CODE_ALPHABET) for _ in range(4)) for _ in range(4))


def normalize_code(text):
    """Form that is hashed: ignores case, spaces and dashes, and accepts O as 0 and I/L as 1."""
    return re.sub(r"[\s-]", "", text).upper().translate(str.maketrans("OIL", "011"))
