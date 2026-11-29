"""GET /products/ query args reach ProductService.search_products.

Query args load with unknown=EXCLUDE, so an undeclared filter is dropped
silently. seller_id, category_id, page and per_page were all undeclared: the
shop pages (mobile and web) listed every product as the shop's own.
"""

from unittest.mock import MagicMock, patch

from marshmallow import EXCLUDE

from app.products.schemas import ProductSearchSchema
from app.products.services import ProductService


def _load(params):
    return ProductSearchSchema().load(params, unknown=EXCLUDE)


def test_schema_keeps_seller_category_and_paging():
    args = _load({"seller_id": "4", "category_id": "2", "page": "3", "per_page": "50"})
    assert args["seller_id"] == 4
    assert args["category_id"] == 2
    assert args["page"] == 3
    assert args["per_page"] == 50


def test_schema_paging_defaults():
    args = _load({})
    assert args["page"] == 1
    assert args["per_page"] == 20
    assert "seller_id" not in args


def test_schema_rejects_out_of_range_paging():
    from marshmallow import ValidationError
    import pytest

    with pytest.raises(ValidationError):
        _load({"per_page": "500"})
    with pytest.raises(ValidationError):
        _load({"seller_id": "0"})


class _RecordingQuery:
    """Stands in for the SQLAlchemy query and records each filter clause."""

    def __init__(self):
        self.clauses = []

    def filter(self, *clauses):
        self.clauses.extend(str(c) for c in clauses)
        return self

    def join(self, *a, **k):
        return self

    def order_by(self, *a):
        return self


def _run_search(args):
    query = _RecordingQuery()
    paginator = MagicMock()
    paginator.query = query
    paginator.paginate.return_value = {
        "items": [],
        "page": 1,
        "per_page": 20,
        "total_items": 0,
        "total_pages": 0,
    }
    session = MagicMock()
    session.query.return_value.filter_by.return_value.options.return_value = query
    with patch("app.products.services.session_scope") as scope, patch(
        "app.products.services.Paginator", return_value=paginator
    ) as paginator_cls:
        scope.return_value.__enter__.return_value = session
        ProductService.search_products(args)
    return query.clauses, paginator_cls


def test_seller_id_filters_products():
    clauses, _ = _run_search({"seller_id": 4, "page": 1, "per_page": 20})
    assert any("seller_id" in c for c in clauses)


def test_no_seller_filter_without_seller_id():
    clauses, _ = _run_search({"page": 1, "per_page": 20})
    assert not any("seller_id" in c for c in clauses)


def test_paging_reaches_paginator():
    _, paginator_cls = _run_search({"page": 2, "per_page": 50})
    paginator_cls.assert_called_once()
    assert paginator_cls.call_args.kwargs == {"page": 2, "per_page": 50}
