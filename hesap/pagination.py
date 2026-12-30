"""Paging shared by the transaction, customer and invoice lists."""

import re


DEFAULT_LIMIT = 50
MAX_LIMIT = 200


def _positive_int(text):
    """The whole number in ``text``; 0 when it is not one."""
    try:
        return int(text) if re.fullmatch("[0-9]+", text) else 0
    except ValueError:  # Python binlerce basamaklı metni sayıya çevirmez.
        return 0


def requested_page(args):
    """Return (page, limit), or None when the query string has neither.

    Raises ValueError for an invalid value.
    """
    if "page" not in args and "limit" not in args:
        return None
    page = _positive_int(args.get("page", "1"))
    limit = _positive_int(args.get("limit", str(DEFAULT_LIMIT)))
    if page < 1:
        raise ValueError("Sayfa numarası 1 veya daha büyük bir tam sayı olmalıdır.")
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"Sayfadaki kayıt sayısı 1–{MAX_LIMIT} arasında bir tam sayı olmalıdır.")
    return page, limit


def load_list(connection, columns, source, order, params, as_item, paging):
    """Return the whole list, or one page of it with the total when ``paging`` is (page, limit).

    ``source`` is the FROM and WHERE part; the total and the page both use it.
    ``order`` must end with a unique column, so that no record repeats or gets lost between pages.
    """
    sql = f"SELECT {columns} {source} {order}"
    if paging is None:
        return [as_item(row) for row in connection.execute(sql, params)]
    page, limit = paging
    total = connection.execute(f"SELECT COUNT(*) {source}", params).fetchone()[0]
    offset = (page - 1) * limit
    # Son sayfadan sonrası sorgulanmaz; 64 bite sığmayan bir OFFSET de böylece SQLite'a gitmez.
    rows = connection.execute(f"{sql} LIMIT ? OFFSET ?", (*params, limit, offset)) if offset < total else ()
    return {"items": [as_item(row) for row in rows], "total": total, "page": page, "limit": limit}
