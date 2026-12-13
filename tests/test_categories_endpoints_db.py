"""Category endpoints against a real database.

Both read bugs here were invisible to mocked sessions because they were SQL
and ORM failures, not logic:

  * GET /categories/<id>/products eager-loaded
    ``db.relationship("Seller").user`` -- a fresh, unmapped relationship has
    no ``.user``, so every call was a 500.
  * GET /categories/tags ordered by ``array_length(Tag.products, 1)``, handing
    Postgres a relationship as if it were an array column.

And the writes (create/update category, create tag) were open to any signed
in user behind a "TODO: Add admin check". They now need catalog.manage.

Gated on RUN_DB_TESTS=1 like the other real-database tests: it writes rows.
"""

import os
import uuid

import pytest

from app.categories.models import Category, ProductCategory, ProductTag, Tag
from app.libs.auth_tokens import generate_auth_token
from app.products.models import Product, ProductStatus
from app.users.models import Seller, User
from external.database import db
from main.setup import create_flask_app

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_DB_TESTS") != "1",
    reason=(
        "requires a disposable database; set RUN_DB_TESTS=1 only when DB_* "
        "points at a throwaway Postgres instance"
    ),
)


@pytest.fixture(scope="module")
def app():
    flask_app = create_flask_app()
    flask_app.config["TESTING"] = True
    return flask_app


@pytest.fixture
def world(app):
    """One category holding two active products and a draft, three tags used
    2/1/0 times, and one user per access level. Removed afterwards."""
    marker = uuid.uuid4().hex[:8]
    made_users, created_category_names, created_tag_names = [], [], []

    with app.app_context():

        def user(suffix, **kw):
            u = User(
                email=f"{marker}-{suffix}@markt.test",
                username=f"c{marker}{suffix}",
                email_verified=True,
                is_active=True,
                **kw,
            )
            u.set_password("Passw0rdy")
            db.session.add(u)
            db.session.flush()
            made_users.append(u.id)
            return u

        shop_owner = user("shop", is_seller=True)
        seller = Seller(user_id=shop_owner.id, shop_name=f"Shop {marker}")
        db.session.add(seller)
        db.session.flush()

        category = Category(name=f"cat-{marker}", slug=f"cat-{marker}")
        empty = Category(name=f"empty-{marker}", slug=f"empty-{marker}")
        db.session.add_all([category, empty])
        db.session.flush()

        products = []
        for i, status in enumerate(
            [ProductStatus.ACTIVE, ProductStatus.ACTIVE, ProductStatus.DRAFT]
        ):
            p = Product(
                seller_id=seller.id, name=f"P{i} {marker}", price=1000 + i, stock=3
            )
            p.status = status
            db.session.add(p)
            db.session.flush()
            db.session.add(ProductCategory(product_id=p.id, category_id=category.id))
            products.append(p)

        tags = [Tag(name=f"{n}-{marker}", slug=f"{n}-{marker}") for n in "abc"]
        db.session.add_all(tags)
        db.session.flush()
        # c is used twice, a once, b never -- so the ranking is not just
        # insertion or alphabetical order.
        db.session.add_all(
            [
                ProductTag(product_id=products[0].id, tag_id=tags[2].id),
                ProductTag(product_id=products[1].id, tag_id=tags[2].id),
                ProductTag(product_id=products[0].id, tag_id=tags[0].id),
            ]
        )

        people = {
            "buyer": user("buyer", is_buyer=True),
            "seller": shop_owner,
            "support": user("support", admin_role="support"),
            "catalog": user("catalog", admin_role="catalog"),
            "super": user("super", admin_role="super_admin"),
        }
        db.session.commit()

        w = {
            "marker": marker,
            "category_id": category.id,
            "empty_id": empty.id,
            "active_names": {products[0].name, products[1].name},
            "tag_names": [t.name for t in tags],
            "tokens": {k: generate_auth_token(u.id) for k, u in people.items()},
            "created_categories": created_category_names,
            "created_tags": created_tag_names,
        }
        product_ids = [p.id for p in products]
        tag_ids = [t.id for t in tags]
        category_ids = [category.id, empty.id]
        seller_id = seller.id

    yield w

    with app.app_context():
        db.session.query(ProductTag).filter(ProductTag.tag_id.in_(tag_ids)).delete(
            synchronize_session=False
        )
        db.session.query(ProductCategory).filter(
            ProductCategory.product_id.in_(product_ids)
        ).delete(synchronize_session=False)
        db.session.query(Product).filter(Product.id.in_(product_ids)).delete(
            synchronize_session=False
        )
        db.session.query(Tag).filter(
            Tag.id.in_(tag_ids) | Tag.name.in_(created_tag_names)
        ).delete(synchronize_session=False)
        db.session.query(Category).filter(
            Category.id.in_(category_ids) | Category.name.in_(created_category_names)
        ).delete(synchronize_session=False)
        db.session.query(Seller).filter_by(id=seller_id).delete()
        db.session.query(User).filter(User.id.in_(made_users)).delete(
            synchronize_session=False
        )
        db.session.commit()


def _auth(world, who):
    return {"Authorization": f"Bearer {world['tokens'][who]}"}


# --- reads ----------------------------------------------------------------


def test_category_products_lists_only_active_products(app, world):
    r = app.test_client().get(
        f"/api/v1/categories/{world['category_id']}/products?page=1&per_page=10"
    )
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert {p["name"] for p in body["products"]} == world["active_names"]
    assert body["pagination"]["total_items"] == 2
    assert body["category"]["id"] == world["category_id"]


def test_an_empty_category_is_an_empty_page_not_an_error(app, world):
    r = app.test_client().get(f"/api/v1/categories/{world['empty_id']}/products")
    assert r.status_code == 200
    assert r.get_json()["products"] == []


def test_an_unknown_category_is_404(app, world):
    assert (
        app.test_client().get("/api/v1/categories/999999999/products").status_code
        == 404
    )


def test_popular_tags_are_ranked_by_how_many_products_use_them(app, world):
    r = app.test_client().get("/api/v1/categories/tags")
    assert r.status_code == 200, r.get_json()
    mine = [t["name"] for t in r.get_json() if t["name"].endswith(world["marker"])]
    a, b, c = world["tag_names"]
    assert mine == [c, a, b]


# --- writes ---------------------------------------------------------------


@pytest.mark.parametrize(
    "who,expected", [(None, 401), ("buyer", 403), ("seller", 403), ("support", 403)]
)
def test_only_catalog_staff_can_create_a_category(app, world, who, expected):
    name = f"nope-{world['marker']}-{who}"
    world["created_categories"].append(name)
    headers = _auth(world, who) if who else {}
    r = app.test_client().post(
        "/api/v1/categories/", json={"name": name, "description": "x"}, headers=headers
    )
    assert r.status_code == expected
    with app.app_context():
        assert Category.query.filter_by(name=name).count() == 0


@pytest.mark.parametrize("who", ["catalog", "super"])
def test_catalog_staff_and_super_admins_can_create_a_category(app, world, who):
    name = f"ok-{world['marker']}-{who}"
    world["created_categories"].append(name)
    r = app.test_client().post(
        "/api/v1/categories/",
        json={"name": name, "description": "x"},
        headers=_auth(world, who),
    )
    assert r.status_code == 201, r.get_json()


def test_a_customer_cannot_rename_a_category(app, world):
    r = app.test_client().put(
        f"/api/v1/categories/{world['category_id']}",
        json={"name": "Hacked", "description": "x"},
        headers=_auth(world, "buyer"),
    )
    assert r.status_code == 403
    with app.app_context():
        assert db.session.get(Category, world["category_id"]).name != "Hacked"


def test_only_catalog_staff_can_create_a_tag(app, world):
    client = app.test_client()
    denied = f"spam-{world['marker']}"
    allowed = f"official-{world['marker']}"
    world["created_tags"] += [denied, allowed]

    r = client.post(
        "/api/v1/categories/tags",
        json={"name": denied},
        headers=_auth(world, "buyer"),
    )
    assert r.status_code == 403

    r = client.post(
        "/api/v1/categories/tags",
        json={"name": allowed, "slug": allowed},
        headers=_auth(world, "catalog"),
    )
    assert r.status_code == 201, r.get_json()
